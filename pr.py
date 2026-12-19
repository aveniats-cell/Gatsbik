import re
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
import db

MOSCOW = ZoneInfo("Europe/Moscow")
URL_RE = re.compile(r"^https?://", re.IGNORECASE)


def new_task_id():
    return uuid.uuid4().hex[:10]


def parse_buttons(text):
    buttons = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        if " - " not in line:
            raise ValueError(f"Строка {line_no}: используй формат «Название - ссылка».")
        label, url = line.split(" - ", 1)
        label, url = label.strip(), url.strip()
        if not label:
            raise ValueError(f"Строка {line_no}: пустое название кнопки.")
        if len(label) > 64:
            raise ValueError(f"Строка {line_no}: название кнопки длиннее 64 символов.")
        if not URL_RE.match(url):
            raise ValueError(f"Строка {line_no}: ссылка должна начинаться с http:// или https://.")
        if len(url) > _url_limit():
            raise ValueError(f"Строка {line_no}: ссылка слишком длинная.")
        buttons.append({"label": label, "url": url})
    if not buttons:
        raise ValueError("Добавь хотя бы одну кнопку.")
    if len(buttons) > 100:
        raise ValueError("В одном сообщении Telegram допускается максимум 100 inline-кнопок.")
    return buttons


def _url_limit():
    return 2048


def build_keyboard(buttons):
    # По две кнопки в строке, кнопки являются частью самого сообщения.
    rows = []
    for i in range(0, len(buttons), 2):
        chunk = buttons[i:i + 2]
        rows.append([
            InlineKeyboardButton(item["label"], url=item["url"])
            for item in chunk
        ])
    return InlineKeyboardMarkup(rows)


async def check_chats(bot, raw_lines):
    valid, failed, seen = [], [], set()
    for raw in raw_lines:
        value = raw.strip()
        try:
            chat = await bot.get_chat(value)
            chat_id = chat.id
            if chat_id in seen:
                continue
            seen.add(chat_id)
            me = await bot.get_me()
            member = await bot.get_chat_member(chat_id, me.id)
            status = member.status
            if status not in ("administrator", "creator"):
                raise ValueError("бот не администратор")
            if getattr(chat, "type", "") == "channel":
                if not getattr(member, "can_post_messages", False):
                    raise ValueError("нет права «Публикация сообщений»")
                if not getattr(member, "can_delete_messages", False):
                    raise ValueError("нет права «Удаление сообщений»")
            valid.append({
                "chat_id": chat_id,
                "title": chat.title or chat.username or str(chat_id),
            })
        except (TelegramError, ValueError) as exc:
            failed.append((value, str(exc) or "чат недоступен"))
        except Exception as exc:
            failed.append((value, f"ошибка проверки: {exc}"))
    return valid, failed


async def publish_to_chats(bot, targets, buttons):
    sent, failed = [], []
    markup = build_keyboard(buttons)
    for target in targets:
        try:
            message = await bot.send_message(
                chat_id=target["chat_id"],
                text="📢 Полезные ссылки:",
                reply_markup=markup,
                disable_web_page_preview=True,
            )
            sent.append({
                "chat_id": target["chat_id"],
                "chat_title": target["title"],
                "message_id": message.message_id,
            })
        except TelegramError as exc:
            failed.append((target["title"], str(exc)))
    return sent, failed


async def delete_task_messages(bot, task_id):
    messages = await db.get_task_messages(task_id)
    deleted = failed = 0
    for item in messages:
        try:
            await bot.delete_message(
                chat_id=item["chat_id"],
                message_id=item["message_id"],
            )
            deleted += 1
        except TelegramError:
            failed += 1
    return {"deleted": deleted, "failed": failed}


async def scheduled_delete(context):
    task_id = context.job.data
    result = await delete_task_messages(context.bot, task_id)
    await db.mark_task_deleted(task_id)
    # Не отправляем служебное сообщение в группы: удаляется только PR-публикация.


def schedule_delete(application, task_id, due: datetime):
    application.job_queue.run_once(
        scheduled_delete,
        when=due,
        data=task_id,
        name=f"pr-delete-{task_id}",
    )


def cancel_scheduled_delete(application, task_id):
    for job in application.job_queue.get_jobs_by_name(f"pr-delete-{task_id}"):
        job.schedule_removal()
