import html
import json
import logging
import os
import re
import time
from typing import Optional

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

import db

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=os.getenv("LOG_LEVEL", "INFO"),
)
log = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_RAW = os.getenv("ADMIN_ID", os.getenv("ID", "")).strip()
if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN в переменных окружения Render.")
if not ADMIN_RAW:
    raise RuntimeError("Не задан ADMIN_ID (или ID) в переменных окружения Render.")
try:
    ADMIN_IDS = {int(x.strip()) for x in ADMIN_RAW.split(",") if x.strip()}
except ValueError as exc:
    raise RuntimeError("ADMIN_ID/ID должен содержать числовые Telegram ID через запятую.") from exc

ADD_CHANNELS = 1
CHANNELS_SETTING_KEY = "required_channels_json"


def is_admin(update: Update) -> bool:
    return bool(update.effective_user and update.effective_user.id in ADMIN_IDS)


async def deny(update: Update):
    if update.effective_message:
        await update.effective_message.reply_text("⛔ Эта команда доступна только администратору.")


def channel_ref_from_message(message) -> Optional[object]:
    """Получает ID/username канала из пересланного поста или текста."""
    origin = getattr(message, "forward_origin", None)
    origin_chat = getattr(origin, "chat", None) if origin else None
    if origin_chat:
        return origin_chat.id

    old_forward = getattr(message, "forward_from_chat", None)
    if old_forward:
        return old_forward.id

    shared = getattr(message, "chat_shared", None)
    if shared:
        return shared.chat_id

    text = (message.text or "").strip()
    if text.startswith("@"):
        return text
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    match = re.fullmatch(
        r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{5,})/?",
        text,
        flags=re.IGNORECASE,
    )
    if match:
        return "@" + match.group(1)
    return None


async def load_required_channels(application: Application):
    """Загружает список обязательных каналов из Turso при старте."""
    await db.init_db()
    raw = await db.get_setting(CHANNELS_SETTING_KEY)
    channels = []
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                channels = [item for item in parsed if isinstance(item, dict) and item.get("id")]
        except (TypeError, json.JSONDecodeError):
            log.exception("Некорректный список обязательных каналов в базе данных")

    # Миграция старой настройки с одним каналом, если она осталась от прошлой версии.
    if not channels:
        old_id = await db.get_setting("required_channel_id")
        if old_id:
            channels = [{
                "id": str(old_id),
                "title": await db.get_setting("required_channel_title", str(old_id)),
                "url": await db.get_setting("required_channel_url", ""),
            }]
            await db.set_setting(CHANNELS_SETTING_KEY, json.dumps(channels, ensure_ascii=False))

    application.bot_data["required_channels"] = channels
    log.info("Loaded %s required channel(s)", len(channels))


async def setchannels_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny(update)
        return ConversationHandler.END
    if update.effective_chat.type != "private":
        await update.effective_message.reply_text("Настрой список каналов в личном чате с ботом.")
        return ConversationHandler.END

    context.user_data["pending_required_channels"] = []
    await update.effective_message.reply_text(
        "Настройка обязательной подписки. Этот список заменит предыдущий.\n\n"
        "Отправляй каналы любым удобным способом:\n"
        "• @username канала;\n"
        "• числовой ID канала;\n"
        "• ссылку t.me/username;\n"
        "• пересланный пост из канала.\n\n"
        "Можно отправить несколько каналов одним сообщением (каждый с новой строки) "
        "или пересылать посты по одному. Бот должен быть администратором в каждом канале.\n\n"
        "Когда добавишь все каналы, нажми «Сохранить список».",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Сохранить список", callback_data="channels:save")],
            [InlineKeyboardButton("Отмена", callback_data="channels:cancel")],
        ]),
    )
    return ADD_CHANNELS


async def receive_channel_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny(update)
        return ConversationHandler.END

    message = update.effective_message
    refs = []
    # Пересланный пост содержит ровно один канал.
    forwarded_ref = channel_ref_from_message(message)
    if forwarded_ref is not None:
        refs = [forwarded_ref]
    else:
        refs = [line.strip() for line in (message.text or "").splitlines() if line.strip()]

    if not refs:
        await message.reply_text("Не удалось определить канал. Пришли @username, ID или пост из канала.")
        return ADD_CHANNELS

    pending = context.user_data.setdefault("pending_required_channels", [])
    known_ids = {str(item["id"]) for item in pending}
    added, errors = [], []
    bot_user = await context.bot.get_me()

    for ref in refs:
        # Если это не пересланный пост, разрешаем только username, числовой ID или t.me URL.
        if isinstance(ref, str) and not (ref.startswith("@") or re.fullmatch(r"-?\d+", ref)):
            match = re.fullmatch(
                r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{5,})/?",
                ref,
                flags=re.IGNORECASE,
            )
            if match:
                ref = "@" + match.group(1)
            else:
                errors.append(f"{ref}: неверный формат")
                continue
        try:
            channel = await context.bot.get_chat(ref)
            if channel.type != "channel":
                errors.append(f"{ref}: это не канал")
                continue
            if str(channel.id) in known_ids:
                errors.append(f"{channel.title or channel.id}: уже добавлен")
                continue

            bot_member = await context.bot.get_chat_member(channel.id, bot_user.id)
            if bot_member.status not in ("administrator", "creator"):
                errors.append(f"{channel.title or channel.id}: сначала сделай бота администратором")
                continue

            if channel.username:
                join_url = f"https://t.me/{channel.username}"
            else:
                # Для приватного канала создаём ссылку, по которой участник сможет вступить.
                join_url = getattr(channel, "invite_link", None) or ""
                if not join_url:
                    try:
                        invite = await context.bot.create_chat_invite_link(
                            chat_id=channel.id,
                            name="Обязательная подписка",
                        )
                        join_url = invite.invite_link
                    except TelegramError:
                        errors.append(
                            f"{channel.title or channel.id}: не удалось создать ссылку. "
                            "Дай боту право приглашать пользователей в канал."
                        )
                        continue

            item = {
                "id": str(channel.id),
                "title": channel.title or channel.username or str(channel.id),
                "url": join_url,
            }
            pending.append(item)
            known_ids.add(str(channel.id))
            added.append(item["title"])
        except TelegramError as exc:
            log.warning("Could not add required channel %r: %s", ref, exc)
            errors.append(f"{ref}: Telegram не смог получить доступ к каналу")

    response = []
    if added:
        response.append("✅ Добавлено: " + ", ".join(added))
    if errors:
        response.append("⚠️ Не добавлено:\n" + "\n".join("• " + item for item in errors))
    response.append(f"\nВсего в списке: {len(pending)}. Можешь отправить ещё каналы или сохранить список.")
    await message.reply_text(
        "\n\n".join(response),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Сохранить список", callback_data="channels:save")],
            [InlineKeyboardButton("Отмена", callback_data="channels:cancel")],
        ]),
    )
    return ADD_CHANNELS


async def finish_channel_setup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not is_admin(update):
        await query.edit_message_text("⛔ Эта настройка доступна только администратору.")
        return ConversationHandler.END

    if query.data == "channels:cancel":
        context.user_data.pop("pending_required_channels", None)
        await query.edit_message_text("Настройка отменена. Старый список каналов не изменён.")
        return ConversationHandler.END

    channels = context.user_data.get("pending_required_channels", [])
    if not channels:
        await query.answer("Сначала добавь хотя бы один канал.", show_alert=True)
        return ADD_CHANNELS

    await db.set_setting(CHANNELS_SETTING_KEY, json.dumps(channels, ensure_ascii=False))
    # Обновляем конфигурацию сразу, без перезапуска Render.
    context.application.bot_data["required_channels"] = channels
    # Удаляем старую одиночную настройку, чтобы не путала при следующей миграции.
    for key in ("required_channel_id", "required_channel_title", "required_channel_url"):
        await db.delete_setting(key)
    context.user_data.pop("pending_required_channels", None)

    channel_names = "\n".join(f"• {html.escape(item['title'])}" for item in channels)
    await query.edit_message_text(
        f"✅ Сохранено обязательных каналов: {len(channels)}\n\n{channel_names}\n\n"
        "Теперь пользователь должен быть подписан на ВСЕ эти каналы, иначе его сообщение в группе будет удалено.",
        parse_mode="HTML",
    )
    return ConversationHandler.END


async def show_channels(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    channels = context.application.bot_data.get("required_channels", [])
    if not channels:
        await update.effective_message.reply_text("Список обязательных каналов пуст. Используй /setchannels.")
        return
    body = "\n".join(f"{index}. {item['title']} ({item['id']})" for index, item in enumerate(channels, 1))
    await update.effective_message.reply_text(
        f"Обязательные каналы ({len(channels)}):\n{body}\n\n"
        "Изменить список: /setchannels\nОтключить проверку: /disablechannels"
    )


async def disable_channels(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    await db.delete_setting(CHANNELS_SETTING_KEY)
    for key in ("required_channel_id", "required_channel_title", "required_channel_url"):
        await db.delete_setting(key)
    context.application.bot_data["required_channels"] = []
    await update.effective_message.reply_text("Обязательная подписка отключена.")


async def check_user_channels(user_id: int, context: ContextTypes.DEFAULT_TYPE):
    """Возвращает список каналов, на которые пользователь ещё не подписан."""
    channels = context.application.bot_data.get("required_channels", [])
    missing = []
    for channel in channels:
        try:
            member = await context.bot.get_chat_member(int(channel["id"]), user_id)
            subscribed = member.status in ("member", "administrator", "creator")
            if member.status == "restricted":
                subscribed = bool(getattr(member, "is_member", False))
            if not subscribed:
                missing.append(channel)
        except TelegramError as exc:
            log.warning(
                "Cannot check user %s in required channel %s: %s",
                user_id, channel.get("id"), exc,
            )
            # Если проверку выполнить невозможно, не пропускаем пользователя молча.
            missing.append(channel)
    return missing


async def enforce_subscription(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if (
        not message or not user or not chat
        or chat.type not in ("group", "supergroup")
        or user.is_bot or user.id in ADMIN_IDS
    ):
        return

    channels = context.application.bot_data.get("required_channels", [])
    if not channels:
        return

    missing = await check_user_channels(user.id, context)
    if not missing:
        return

    try:
        await message.delete()
    except TelegramError as exc:
        log.warning(
            "Could not delete message %s in group %s: %s",
            message.message_id, chat.id, exc,
        )

    # Чтобы не засорять чат одинаковыми предупреждениями, напоминаем не чаще раза в 45 секунд.
    now = time.monotonic()
    notice_times = context.chat_data.setdefault("subscription_notice_times", {})
    last_notice = notice_times.get(user.id, 0)
    if now - last_notice >= 45:
        notice_times[user.id] = now
        keyboard = [
            [InlineKeyboardButton(f"📢 Подписаться: {item['title'][:45]}", url=item["url"])]
            for item in missing
            if item.get("url")
        ]
        keyboard.append([InlineKeyboardButton("✅ Проверить подписку", callback_data=f"subcheck:{user.id}")])
        names = ", ".join(html.escape(item["title"]) for item in missing)
        try:
            await context.bot.send_message(
                chat_id=chat.id,
                text=(
                    f"{user.mention_html()}, чтобы писать в этой группе, "
                    f"подпишись на все обязательные каналы.\n"
                    f"Не хватает подписки: <b>{names}</b>\n\n"
                    "После подписки нажми «Проверить подписку» и отправь своё сообщение ещё раз."
                ),
                reply_markup=InlineKeyboardMarkup(keyboard),
                parse_mode="HTML",
                reply_to_message_id=message.message_id,
                allow_sending_without_reply=True,
            )
        except TelegramError as exc:
            log.warning("Could not send subscription notice to group %s: %s", chat.id, exc)

    # Не передаём сообщение неподписанного пользователя остальным обработчикам.
    raise ApplicationHandlerStop


async def subscription_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user
    if not user:
        await query.answer()
        return
    try:
        allowed_user_id = int(query.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await query.answer()
        return
    if user.id != allowed_user_id:
        await query.answer("Эта кнопка предназначена другому пользователю.", show_alert=True)
        return
    await query.answer()
    missing = await check_user_channels(user.id, context)
    if not missing:
        try:
            await query.edit_message_text(
                "✅ Подписка подтверждена. Теперь отправь своё сообщение в группу ещё раз."
            )
        except TelegramError:
            await query.answer("✅ Подписка подтверждена. Теперь можно писать.", show_alert=True)
    else:
        names = ", ".join(item["title"] for item in missing)
        await query.answer(
            f"Подписка пока не найдена: {names}. Подпишись на все каналы и проверь ещё раз.",
            show_alert=True,
        )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_admin(update):
        await update.effective_message.reply_text(
            "Бот проверки обязательной подписки.\n\n"
            "/setchannels — задать список каналов (можно несколько)\n"
            "/channels — посмотреть список\n"
            "/disablechannels — отключить проверку\n"
            "/cancel — отменить настройку\n\n"
            "В группе бот удаляет сообщения пользователей, которые не подписаны на ВСЕ заданные каналы, "
            "и отправляет сообщение с кнопками подписки."
        )
    else:
        await update.effective_message.reply_text(
            "Это бот проверки обязательной подписки. Чтобы писать в группе, подпишись на все каналы, "
            "которые указаны администраторами группы."
        )


async def cancel_setup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny(update)
        return ConversationHandler.END
    context.user_data.pop("pending_required_channels", None)
    await update.effective_message.reply_text("Настройка отменена. Сохранённый список каналов не изменён.")
    return ConversationHandler.END


def main():
    app = Application.builder().token(BOT_TOKEN).post_init(load_required_channels).build()

    setup_conversation = ConversationHandler(
        entry_points=[
            CommandHandler("setchannels", setchannels_start),
            CommandHandler("setchannel", setchannels_start),
        ],
        states={
            ADD_CHANNELS: [
                CallbackQueryHandler(finish_channel_setup, pattern=r"^channels:(save|cancel)$"),
                MessageHandler(filters.ALL & ~filters.COMMAND, receive_channel_input),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_setup)],
        allow_reentry=True,
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler(["channels", "channel"], show_channels))
    app.add_handler(CommandHandler(["disablechannels", "disablechannel"], disable_channels))
    app.add_handler(CallbackQueryHandler(subscription_callback, pattern=r"^subcheck:\d+$"))

    # Эта проверка выполняется до любых других обработчиков групповых сообщений.
    app.add_handler(
        MessageHandler(filters.ChatType.GROUPS, enforce_subscription),
        group=-1,
    )
    app.add_handler(setup_conversation)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
