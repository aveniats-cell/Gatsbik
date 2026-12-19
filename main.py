import logging
import os
import re
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ConversationHandler, ContextTypes, ApplicationHandlerStop, filters,
)

import db
import pr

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

MOSCOW = ZoneInfo("Europe/Moscow")
(
    GROUPS, BUTTONS, CONFIRM, DELETE_MODE, DELETE_TIME,
    SET_CHANNEL, SET_CHANNEL_LINK,
) = range(7)


def is_admin(update: Update) -> bool:
    return bool(update.effective_user and update.effective_user.id in ADMIN_IDS)


async def deny(update: Update):
    if update.effective_message:
        await update.effective_message.reply_text("⛔ Эта команда доступна только администратору.")


def _is_private_chat(update: Update) -> bool:
    return bool(update.effective_chat and update.effective_chat.type == "private")


async def setchannel_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny(update)
        return ConversationHandler.END
    if not _is_private_chat(update):
        await update.effective_message.reply_text(
            "Настраивать обязательный канал нужно в личном чате с ботом."
        )
        return ConversationHandler.END
    await update.effective_message.reply_text(
        "Отправь @username или числовой ID канала.\n"
        "Также можно просто переслать сюда любой пост из нужного канала.\n\n"
        "Бот проверит, что он добавлен администратором в этот канал."
    )
    return SET_CHANNEL


def _channel_id_from_message(message):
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
    if not text:
        return None

    # Поддерживаем @username, числовой ID и публичную ссылку t.me/username.
    if text.startswith("@"):
        return text
    if re.fullmatch(r"-?\d+", text):
        try:
            return int(text)
        except ValueError:
            return None

    match = re.fullmatch(
        r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{5,})/?",
        text,
        flags=re.IGNORECASE,
    )
    if match:
        return "@" + match.group(1)
    return None


async def _save_required_channel(context, chat, invite_url):
    config = {
        "id": str(chat.id),
        "title": chat.title or chat.username or str(chat.id),
        "url": invite_url,
    }
    await db.set_setting("required_channel_id", config["id"])
    await db.set_setting("required_channel_title", config["title"])
    await db.set_setting("required_channel_url", config["url"])
    context.application.bot_data["required_channel"] = config


async def receive_required_channel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny(update)
        return ConversationHandler.END
    if not _is_private_chat(update):
        await update.effective_message.reply_text(
            "Пришли канал в личном чате с ботом."
        )
        return SET_CHANNEL

    message = update.effective_message
    channel_ref = _channel_id_from_message(message)
    if channel_ref is None:
        await message.reply_text(
            "Не удалось определить канал. Пришли @username, числовой ID "
            "или перешли пост именно из канала."
        )
        return SET_CHANNEL

    status_msg = await message.reply_text("Проверяю канал и права бота…")
    try:
        channel = await context.bot.get_chat(channel_ref)
        if channel.type != "channel":
            await status_msg.edit_text(
                "Это не канал. Пришли username/ID именно Telegram-канала "
                "или перешли пост из него."
            )
            return SET_CHANNEL

        bot_user = await context.bot.get_me()
        bot_member = await context.bot.get_chat_member(channel.id, bot_user.id)
        if bot_member.status not in ("administrator", "creator"):
            await status_msg.edit_text(
                "Бот найден в канале, но не является администратором. "
                "Сначала добавь бота администратором в этот канал, затем отправь канал ещё раз."
            )
            return SET_CHANNEL

        if channel.username:
            invite_url = f"https://t.me/{channel.username}"
        else:
            # Для приватного канала нужна пригласительная ссылка.
            try:
                invite = await context.bot.create_chat_invite_link(
                    chat_id=channel.id,
                    name="Обязательная подписка",
                )
                invite_url = invite.invite_link
            except TelegramError:
                context.user_data["pending_required_channel_id"] = channel.id
                await status_msg.edit_text(
                    "Это приватный канал. Бот не смог создать ссылку-приглашение.\n"
                    "Отправь действующую ссылку-приглашение на этот канал "
                    "(https://t.me/+...)."
                )
                return SET_CHANNEL_LINK

        await _save_required_channel(context, channel, invite_url)
        context.user_data.pop("pending_required_channel_id", None)
        await status_msg.edit_text(
            f"✅ Канал обязательной подписки сохранён: {channel.title or channel.id}\n"
            "Теперь бот будет удалять сообщения пользователей, которые не подписаны."
        )
        return ConversationHandler.END

    except TelegramError as exc:
        log.warning("Channel setup failed for %r: %s", channel_ref, exc)
        await status_msg.edit_text(
            "Не получилось получить доступ к этому каналу. Проверь username/ID "
            "и убедись, что бот добавлен в канал администратором."
        )
        return SET_CHANNEL


async def receive_required_channel_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny(update)
        return ConversationHandler.END

    link = (update.effective_message.text or "").strip()
    if not re.fullmatch(r"https?://t\.me/(?:\+|joinchat/)[A-Za-z0-9_-]+/?", link):
        await update.effective_message.reply_text(
            "Пришли полную пригласительную ссылку приватного канала, "
            "например https://t.me/+...."
        )
        return SET_CHANNEL_LINK

    channel_id = context.user_data.get("pending_required_channel_id")
    if not channel_id:
        await update.effective_message.reply_text(
            "Потерялся выбранный канал. Начни заново командой /setchannel."
        )
        return ConversationHandler.END

    try:
        channel = await context.bot.get_chat(channel_id)
        await _save_required_channel(context, channel, link)
    except TelegramError as exc:
        log.warning("Could not save private channel invite URL: %s", exc)
        await update.effective_message.reply_text(
            "Не удалось сохранить канал. Повтори настройку через /setchannel."
        )
        return ConversationHandler.END

    context.user_data.pop("pending_required_channel_id", None)
    await update.effective_message.reply_text(
        f"✅ Приватный канал сохранён: {channel.title or channel.id}\n"
        "Обязательная подписка включена."
    )
    return ConversationHandler.END


async def channel_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    config = context.application.bot_data.get("required_channel")
    if not config:
        await update.effective_message.reply_text(
            "Обязательный канал пока не выбран. Используй /setchannel."
        )
        return
    await update.effective_message.reply_text(
        f"Текущий канал обязательной подписки: {config['title']}\n"
        f"ID: {config['id']}\n"
        "Изменить: /setchannel\nОтключить: /disablechannel"
    )


async def disable_channel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    for key in ("required_channel_id", "required_channel_title", "required_channel_url"):
        await db.delete_setting(key)
    context.application.bot_data.pop("required_channel", None)
    await update.effective_message.reply_text(
        "Обязательная подписка отключена. Сообщения больше не проверяются."
    )


async def check_subscription(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> bool:
    config = context.application.bot_data.get("required_channel")
    if not config:
        return True
    try:
        member = await context.bot.get_chat_member(int(config["id"]), user_id)
        if member.status in ("member", "administrator", "creator"):
            return True
        return member.status == "restricted" and bool(getattr(member, "is_member", False))
    except TelegramError as exc:
        log.warning("Cannot check subscription for user %s: %s", user_id, exc)
        return False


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

    config = context.application.bot_data.get("required_channel")
    if not config or await check_subscription(user.id, context):
        return

    try:
        await message.delete()
    except TelegramError as exc:
        log.warning(
            "Could not delete message %s in group %s: %s",
            message.message_id, chat.id, exc,
        )

    # Не засоряем группу повторяющимися напоминаниями.
    now = time.time()
    notice_times = context.chat_data.setdefault("subscription_notice_times", {})
    last_notice = notice_times.get(user.id, 0)
    if now - last_notice >= 45:
        notice_times[user.id] = now
        rows = []
        if config.get("url"):
            rows.append([
                InlineKeyboardButton("📢 Подписаться на канал", url=config["url"])
            ])
        rows.append([
            InlineKeyboardButton("✅ Проверить подписку", callback_data="subcheck")
        ])
        await context.bot.send_message(
            chat_id=chat.id,
            text=f"{user.mention_html()}, чтобы писать в группе, подпишись на канал: "
                 f"<b>{config['title']}</b>.",
            reply_markup=InlineKeyboardMarkup(rows),
            parse_mode="HTML",
        )

    # Не даём удалённому сообщению обрабатываться другими командами/обработчиками.
    raise ApplicationHandlerStop


async def subscription_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user
    if not user:
        await query.answer()
        return
    if await check_subscription(user.id, context):
        await query.answer(
            "✅ Подписка подтверждена. Теперь ваши сообщения не будут удаляться.",
            show_alert=True,
        )
    else:
        await query.answer(
            "Подписка пока не найдена. Подпишитесь на канал и нажмите ещё раз.",
            show_alert=True,
        )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    await update.effective_message.reply_text(
        "Привет! Я бот для PR-сообщений с встроенными inline-кнопками.\n\n"
        "/prgram — создать PR-задачу\n"
        "/tasks — посмотреть и удалить задачи\n"
        "/setchannel — выбрать канал для обязательной подписки\n"
        "/channel — показать выбранный канал\n"
        "/disablechannel — отключить обязательную подписку\n"
        "/cancel — отменить настройку"
    )


async def prgram(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny(update)
        return ConversationHandler.END
    context.user_data.clear()
    await update.effective_message.reply_text(
        "Шаг 1/4. Добавь меня администратором в нужные группы и каналы.\n"
        "Затем пришли до 50 адресов/ID — по одному на строку.\n\n"
        "Подойдут @username или числовой chat_id (например, -1001234567890).\n"
        "Можно переслать сообщение из группы/канала, чтобы я определил чат.\n\n"
        "Я проверю, что могу публиковать сообщения и удалять свои PR-публикации."
    )
    return GROUPS


def extract_chat_ids(message):
    found = []
    # Пересланные сообщения: поддержка новых Telegram MessageOrigin и старого forward_from_chat.
    origin = getattr(message, "forward_origin", None)
    origin_chat = getattr(origin, "chat", None) if origin else None
    if origin_chat:
        found.append(str(origin_chat.id))
    old_chat = getattr(message, "forward_from_chat", None)
    if old_chat:
        found.append(str(old_chat.id))
    if message.chat_shared:
        found.append(str(message.chat_shared.chat_id))
    return found


async def receive_groups(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    raw_lines = [line.strip() for line in (msg.text or "").splitlines() if line.strip()]
    raw_lines += extract_chat_ids(msg)
    if not raw_lines:
        await msg.reply_text("Не вижу адресов. Пришли @username, числовой ID или пересланное сообщение.")
        return GROUPS
    if len(raw_lines) > 50:
        await msg.reply_text("За одну задачу можно добавить максимум 50 групп/каналов. Пришли список покороче.")
        return GROUPS

    status = await msg.reply_text("Проверяю чаты и права бота…")
    valid, failed = await pr.check_chats(context.bot, raw_lines)
    context.user_data["targets"] = valid
    context.user_data["failed_targets"] = failed
    if not valid:
        await status.edit_text(
            "Не найдено ни одного подходящего чата.\n"
            + "\n".join(f"• {x}: {reason}" for x, reason in failed[:20])
            + "\n\nДобавь бота администратором и отправь список снова."
        )
        return GROUPS

    text = "Проверка завершена.\n\n"
    text += "✅ Доступны:\n" + "\n".join(f"• {x['title']} ({x['chat_id']})" for x in valid)
    if failed:
        text += "\n\n⚠️ Не прошли проверку:\n" + "\n".join(f"• {x}: {reason}" for x, reason in failed)
    text += "\n\nШаг 2/4. Теперь пришли кнопки — каждая с новой строки:\n"
    text += "Название кнопки - https://t.me/ссылка\n\nМаксимум 100 кнопок."
    await status.edit_text(text)
    return BUTTONS


async def receive_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    try:
        buttons = pr.parse_buttons(msg.text or "")
    except ValueError as exc:
        await msg.reply_text(f"❌ {exc}\nПопробуй ещё раз, по одной кнопке на строку.")
        return BUTTONS
    context.user_data["buttons"] = buttons
    keyboard = pr.build_keyboard(buttons)
    preview = "Предпросмотр PR-сообщения:\n\n📢 Полезные ссылки"
    await msg.reply_text(preview, reply_markup=keyboard)
    await msg.reply_text(
        f"Найдено кнопок: {len(buttons)}. Подтвердить публикацию?",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Подтвердить", callback_data="confirm:yes"),
             InlineKeyboardButton("❌ Отмена", callback_data="confirm:no")]
        ]),
    )
    return CONFIRM


async def confirm_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data == "confirm:no":
        await query.edit_message_text("Создание задачи отменено. /prgram — начать заново.")
        return ConversationHandler.END
    await query.edit_message_text("Шаг 3/4. Как удалять PR-сообщения?")
    await query.message.reply_text(
        "Выбери режим:",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("⏰ По времени", callback_data="delete:timed")],
            [InlineKeyboardButton("🖐 Самостоятельно", callback_data="delete:manual")],
        ]),
    )
    return DELETE_MODE


async def choose_delete_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    mode = query.data.split(":", 1)[1]
    context.user_data["delete_mode"] = mode
    if mode == "timed":
        await query.edit_message_text(
            "Пришли дату и время удаления по Москве в формате:\n"
            "ДД.ММ.ГГГГ ЧЧ:ММ\n\nНапример: 12.12.2027 13:30"
        )
        return DELETE_TIME
    await query.edit_message_text("Режим ручного удаления выбран. Публикую сообщения…")
    await publish_task(update, context, delete_at=None)
    return ConversationHandler.END


async def receive_delete_time(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        naive = datetime.strptime(update.effective_message.text.strip(), "%d.%m.%Y %H:%M")
        due = naive.replace(tzinfo=MOSCOW)
        if due <= datetime.now(MOSCOW):
            raise ValueError("Время должно быть в будущем.")
    except ValueError as exc:
        await update.effective_message.reply_text(
            f"❌ {exc}\nФормат: ДД.ММ.ГГГГ ЧЧ:ММ (московское время)."
        )
        return DELETE_TIME
    await update.effective_message.reply_text("Время принято. Публикую сообщения…")
    await publish_task(update, context, delete_at=due)
    return ConversationHandler.END


async def publish_task(update: Update, context: ContextTypes.DEFAULT_TYPE, delete_at):
    targets = context.user_data.get("targets", [])
    buttons = context.user_data.get("buttons", [])
    mode = context.user_data.get("delete_mode", "manual")
    task_id = pr.new_task_id()
    sent, failed = await pr.publish_to_chats(context.bot, targets, buttons)
    if not sent:
        await context.bot.send_message(
            chat_id=update.effective_user.id,
            text="❌ Не удалось опубликовать сообщение ни в одном чате.\n"
                 + "\n".join(f"• {name}: {reason}" for name, reason in failed),
        )
        return
    await db.create_task(
        task_id=task_id,
        owner_id=update.effective_user.id,
        delete_mode=mode,
        delete_at=delete_at.astimezone(timezone.utc).isoformat() if delete_at else None,
        buttons=buttons,
        sent_messages=sent,
    )
    if delete_at:
        pr.schedule_delete(context.application, task_id, delete_at)
    result = f"✅ Задача создана: {task_id}\nОпубликовано: {len(sent)} из {len(targets)} чатов."
    if delete_at:
        result += "\nУдаление: " + delete_at.strftime("%d.%m.%Y %H:%M МСК")
    else:
        result += "\nУдаление: вручную через /tasks"
    if failed:
        result += "\n\nНе опубликовано:\n" + "\n".join(f"• {name}: {reason}" for name, reason in failed)
    await context.bot.send_message(chat_id=update.effective_user.id, text=result)


async def tasks_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await deny(update)
    rows = await db.list_tasks()
    if not rows:
        await update.effective_message.reply_text("Активных PR-задач пока нет.")
        return
    for task in rows:
        mode = "по времени" if task["delete_mode"] == "timed" else "вручную"
        when = ""
        if task["delete_at"]:
            dt = datetime.fromisoformat(task["delete_at"]).astimezone(MOSCOW)
            when = "\nУдаление: " + dt.strftime("%d.%m.%Y %H:%M МСК")
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("🗑 Удалить PR-сообщения", callback_data=f"taskdel:{task['id']}")]
        ])
        await update.effective_message.reply_text(
            f"Задача: {task['id']}\nРежим: {mode}\nЧатов: {task['message_count']}{when}",
            reply_markup=keyboard,
        )


async def delete_task_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not is_admin(update):
        await query.edit_message_text("⛔ Нет доступа.")
        return
    task_id = query.data.split(":", 1)[1]
    task = await db.get_task(task_id)
    if not task or task["status"] != "active":
        await query.edit_message_text("Задача уже удалена или не найдена.")
        return
    results = await pr.delete_task_messages(context.bot, task_id)
    await db.mark_task_deleted(task_id)
    pr.cancel_scheduled_delete(context.application, task_id)
    await query.edit_message_text(
        f"Задача {task_id} обработана.\nУдалено: {results['deleted']}\n"
        f"Не удалось удалить: {results['failed']}"
    )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny(update)
        return ConversationHandler.END
    context.user_data.clear()
    await update.effective_message.reply_text("Настройка отменена.")
    return ConversationHandler.END


async def restore_jobs(application: Application):
    await db.init_db()
    required_channel_id = await db.get_setting("required_channel_id")
    if required_channel_id:
        application.bot_data["required_channel"] = {
            "id": required_channel_id,
            "title": await db.get_setting("required_channel_title", required_channel_id),
            "url": await db.get_setting("required_channel_url", ""),
        }
    pending = await db.list_timed_tasks()
    for task in pending:
        due = datetime.fromisoformat(task["delete_at"]).astimezone(MOSCOW)
        if due <= datetime.now(MOSCOW):
            await pr.delete_task_messages(application.bot, task["id"])
            await db.mark_task_deleted(task["id"])
        else:
            pr.schedule_delete(application, task["id"], due)
    log.info("Database ready; restored %s scheduled tasks", len(pending))


def main():
    app = Application.builder().token(BOT_TOKEN).post_init(restore_jobs).build()
    conversation = ConversationHandler(
        entry_points=[
            CommandHandler("prgram", prgram),
            CommandHandler("setchannel", setchannel_start),
        ],
        states={
            GROUPS: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_groups)],
            BUTTONS: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_buttons)],
            CONFIRM: [CallbackQueryHandler(confirm_buttons, pattern=r"^confirm:")],
            DELETE_MODE: [CallbackQueryHandler(choose_delete_mode, pattern=r"^delete:")],
            DELETE_TIME: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_delete_time)],
            SET_CHANNEL: [MessageHandler(filters.ALL & ~filters.COMMAND, receive_required_channel)],
            SET_CHANNEL_LINK: [MessageHandler(filters.ALL & ~filters.COMMAND, receive_required_channel_link)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("channel", channel_status))
    app.add_handler(CommandHandler("disablechannel", disable_channel))
    app.add_handler(CallbackQueryHandler(subscription_callback, pattern=r"^subcheck$"))
    # Проверка ставится раньше остальных обработчиков: удалённые сообщения
    # неподписанных пользователей не передаются командам и другим обработчикам.
    app.add_handler(
        MessageHandler(filters.ChatType.GROUPS, enforce_subscription),
        group=-1,
    )
    app.add_handler(conversation)
    app.add_handler(CommandHandler("tasks", tasks_command))
    app.add_handler(CallbackQueryHandler(delete_task_callback, pattern=r"^taskdel:"))
    app.add_handler(CommandHandler("cancel", cancel))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
