import asyncio
import os
import re
import logging
from datetime import datetime, timezone

import aiohttp
import libsql_experimental as libsql
from aiogram import Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.types import Message
from aiogram.utils.chat_action import ChatActionSender


# ---------------------------------------------------------------------
# Настройки из переменных окружения
# ---------------------------------------------------------------------

TURSO_URL = os.getenv("TURSO_URL")
TURSO_API = os.getenv("TURSO_API")
CLOUDFLARE = os.getenv("CLOUDFLARE")
CLOUDFLARE_ACCOUNT_ID = os.getenv("CLOUDFLARE_ACCOUNT_ID")
def _read_int_env(name: str, default: int = 0) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        return int(raw)
    except ValueError as exc:
        raise RuntimeError(f"Переменная {name} должна быть целым числом; получено: {raw!r}") from exc


def _read_int_set_env(name: str) -> set[int]:
    raw = os.getenv(name, "").strip()
    values: set[int] = set()
    if not raw:
        return values
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            values.add(int(item))
        except ValueError as exc:
            raise RuntimeError(
                f"Переменная {name}: некорректный ID чата {item!r}. "
                "Укажи числовые ID через запятую."
            ) from exc
    return values


ADM_ID = _read_int_env("ADM_ID")
GROUP_AI = _read_int_set_env("GROUP_AI")

# Llama 3.2 3B была отключена Cloudflare 20.11.2026.
MODEL = "@cf/google/gemma-4-26b-a4b-it"
CLOUDFLARE_URL = (
    f"https://api.cloudflare.com/client/v4/accounts/"
    f"{CLOUDFLARE_ACCOUNT_ID}/ai/run/{MODEL}"
    if CLOUDFLARE_ACCOUNT_ID
    else None
)

# Ищем одно из трёх обращений независимо от регистра.
# Проверка границ не даёт срабатывать на случайную часть другого слова.
TRIGGER_PATTERN = re.compile(
    r"(?<!\w)(?:гатсбик|гэтсбик|гетсбик)(?!\w)",
    re.IGNORECASE,
)

db = None
chat_locks = {}
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------
# База данных Turso
# ---------------------------------------------------------------------

async def init_database():
    global db

    missing = [
        name for name, value in (
            ("TURSO_URL", TURSO_URL),
            ("TURSO_API", TURSO_API),
        )
        if not value
    ]
    if missing:
        raise RuntimeError(
            "Не заданы переменные: " + ", ".join(missing)
        )

    db = libsql.connect(
        database=TURSO_URL,
        auth_token=TURSO_API,
    )

    db.execute("""
        CREATE TABLE IF NOT EXISTS ai_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)

    db.execute("""
        CREATE TABLE IF NOT EXISTS ai_users (
            user_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, day)
        )
    """)

    db.execute("""
        CREATE TABLE IF NOT EXISTS ai_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)

    db.commit()
    logger.info("Подключение к Turso установлено, таблицы проверены")


def close_database():
    """Аккуратно закрывает соединение с Turso при остановке бота."""
    global db
    if db is not None:
        try:
            db.close()
        finally:
            db = None


def db_execute(query, params=()):
    if db is None:
        raise RuntimeError("База данных ещё не инициализирована")
    result = db.execute(query, params)
    db.commit()
    return result


def get_setting(key, default=None):
    row = db.execute(
        "SELECT value FROM ai_settings WHERE key = ?",
        (key,),
    ).fetchone()
    return row[0] if row else default


def set_setting(key, value):
    db_execute(
        """
        INSERT INTO ai_settings (key, value)
        VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (key, str(value)),
    )


def is_ai_enabled(chat_id):
    return get_setting(f"enabled:{chat_id}", "1") == "1"


def get_daily_limit():
    return int(get_setting("daily_limit", "100"))


# ---------------------------------------------------------------------
# История: последние 10 сообщений всего группового чата
# ---------------------------------------------------------------------

def add_history(chat_id, role, content):
    db_execute(
        """
        INSERT INTO ai_history (chat_id, role, content, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (
            chat_id,
            role,
            content,
            datetime.now(timezone.utc).isoformat(),
        ),
    )

    db_execute(
        """
        DELETE FROM ai_history
        WHERE chat_id = ?
          AND id NOT IN (
              SELECT id
              FROM ai_history
              WHERE chat_id = ?
              ORDER BY id DESC
              LIMIT 10
          )
        """,
        (chat_id, chat_id),
    )


def get_history(chat_id):
    rows = db.execute(
        """
        SELECT role, content
        FROM ai_history
        WHERE chat_id = ?
        ORDER BY id ASC
        """,
        (chat_id,),
    ).fetchall()

    return [
        {"role": row[0], "content": row[1]}
        for row in rows
    ]


def reset_history(chat_id):
    db_execute(
        "DELETE FROM ai_history WHERE chat_id = ?",
        (chat_id,),
    )


# ---------------------------------------------------------------------
# Дневной лимит на пользователя
# ---------------------------------------------------------------------

def use_daily_limit(user_id):
    today = datetime.now(timezone.utc).date().isoformat()
    limit = get_daily_limit()

    # Ноль означает полный запрет на обращения к ИИ.
    if limit <= 0:
        return False

    row = db.execute(
        """
        SELECT count
        FROM ai_users
        WHERE user_id = ? AND day = ?
        """,
        (user_id, today),
    ).fetchone()

    current_count = row[0] if row else 0
    if current_count >= limit:
        return False

    db_execute(
        """
        INSERT INTO ai_users (user_id, day, count)
        VALUES (?, ?, 1)
        ON CONFLICT(user_id, day)
        DO UPDATE SET count = count + 1
        """,
        (user_id, today),
    )
    return True


# ---------------------------------------------------------------------
# Запрос к Cloudflare Workers AI
# ---------------------------------------------------------------------

async def generate_ai(chat_id):
    if not CLOUDFLARE or not CLOUDFLARE_ACCOUNT_ID:
        raise RuntimeError(
            "Не заданы CLOUDFLARE или CLOUDFLARE_ACCOUNT_ID"
        )

    history = get_history(chat_id)

    messages = [
        {
            "role": "system",
            "content": (
                "Ты — Гэтсбик, младший ассистент. "
                "Твой отец и создатель — робот @MeGatsby (Гэтсби). "
                "Если спрашивают о твоём создателе или семье, отвечай в рамках этой роли. "
                "Общайся в группе максимально по-дружески, непринуждённо и разговорно, "
                "как свой участник чата, а не как официальный помощник. "
                "Пиши преимущественно на русском, подстраивайся под стиль собеседников. "
                "Иногда можешь использовать разговорные сокращения, намеренно простые "
                "или слегка искажённые формы слов вроде «пр», «нада», «дратути», "
                "а также скобочки и лёгкие шуточные интонации :) "
                "Не делай ошибки в каждом слове и не переигрывай: такой стиль должен "
                "выглядеть естественно и уместно. Сохраняй понятность и грамотность там, "
                "где это важно — например, в инструкциях, фактах и объяснениях. "
                "Не будь навязчивым, не злоупотребляй эмодзи и скобочками. "
                "История содержит сообщения разных участников. "
                "В начале каждого сообщения указано имя или username автора "
                "и его Telegram ID. Не путай участников, отвечай с учётом контекста "
                "и обращайся к человеку по имени, когда это уместно."
            ),
        }
    ]
    messages.extend(history)

    headers = {
        "Authorization": f"Bearer {CLOUDFLARE}",
        "Content-Type": "application/json",
    }
    payload = {
        "messages": messages,
        "max_completion_tokens": 1024,
        "temperature": 0.7,
    }

    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(
            CLOUDFLARE_URL,
            headers=headers,
            json=payload,
        ) as response:
            try:
                data = await response.json(content_type=None)
            except Exception as exc:
                body = await response.text()
                raise RuntimeError(
                    f"Cloudflare вернул не JSON (HTTP {response.status}): "
                    f"{body[:500]}"
                ) from exc

            if not isinstance(data, dict):
                raise RuntimeError(
                    f"Cloudflare вернул неожиданный формат (HTTP {response.status}): "
                    f"{str(data)[:500]}"
                )

            if response.status != 200 or not data.get("success", True):
                raise RuntimeError(
                    f"Cloudflare API error (HTTP {response.status}): "
                    f"{data}"
                )

            result = data.get("result") or {}
            answer = result.get("response") if isinstance(result, dict) else None

            # Резервный разбор OpenAI-совместимого формата ответа.
            if not answer and isinstance(result, dict):
                choices = result.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    message_data = choices[0].get("message") or {}
                    if isinstance(message_data, dict):
                        answer = message_data.get("content")

            if not isinstance(answer, str) or not answer.strip():
                raise RuntimeError(
                    f"В ответе Cloudflare не найден текст ответа: {str(data)[:1000]}"
                )

            return answer.strip()


# ---------------------------------------------------------------------
# Команды администратора
# ---------------------------------------------------------------------

def is_admin(message: Message):
    return bool(
        message.from_user
        and ADM_ID
        and message.from_user.id == ADM_ID
    )


async def restart_ai(message: Message):
    if not is_admin(message):
        return
    if message.chat.id not in GROUP_AI:
        return

    async with chat_locks.setdefault(message.chat.id, asyncio.Lock()):
        reset_history(message.chat.id)

    await message.answer("История Гатсбика очищена.")


async def stop_ai(message: Message):
    if not is_admin(message):
        return
    if message.chat.id not in GROUP_AI:
        return

    set_setting(f"enabled:{message.chat.id}", "0")
    await message.answer("Гатсбик отключён в этой группе.")


async def start_ai(message: Message):
    if not is_admin(message):
        return
    if message.chat.id not in GROUP_AI:
        return

    set_setting(f"enabled:{message.chat.id}", "1")
    await message.answer("Гатсбик снова включён в этой группе.")


async def limit_ai(message: Message, command: CommandObject):
    if not is_admin(message):
        return

    if not command.args:
        await message.answer(
            f"Текущий дневной лимит: {get_daily_limit()} сообщений на человека.\n"
            "Использование: /limitai 100\n"
            "Допустимый диапазон: 0–10000. Ноль отключает обращения."
        )
        return

    try:
        limit = int(command.args.strip())
        if not 0 <= limit <= 10000:
            raise ValueError
    except ValueError:
        await message.answer("Укажи целое число от 0 до 10000.")
        return

    set_setting("daily_limit", limit)
    await message.answer(
        f"Дневной лимит установлен: {limit} сообщений на человека."
    )


# ---------------------------------------------------------------------
# Обработчик сообщений
# ---------------------------------------------------------------------

def split_telegram_text(text: str, limit: int = 3900) -> list[str]:
    """Разбивает текст по лимиту UTF-16 units Telegram, не разрезая символы."""
    chunks: list[str] = []
    current: list[str] = []
    current_units = 0

    for char in text:
        units = 2 if ord(char) > 0xFFFF else 1
        if current and current_units + units > limit:
            chunks.append("".join(current))
            current = []
            current_units = 0
        current.append(char)
        current_units += units

    if current:
        chunks.append("".join(current))
    return chunks


async def ai_handler(message: Message):
    chat_id = message.chat.id
    user = message.from_user
    text = message.text

    if chat_id not in GROUP_AI:
        return
    if not user or user.is_bot:
        return
    if not text or text.startswith("/"):
        return
    if not TRIGGER_PATTERN.search(text):
        return

    try:
        if not is_ai_enabled(chat_id):
            return

        # Списываем лимит только на сообщения с обращением к боту.
        if not use_daily_limit(user.id):
            return

        username = f"@{user.username}" if user.username else user.full_name
        clean_text = TRIGGER_PATTERN.sub("", text).strip()
        if not clean_text:
            clean_text = "Пользователь просто обратился к тебе."

        user_message = f"{username} (ID: {user.id}): {clean_text}"

        # Не допускаем параллельного перемешивания истории одного чата.
        lock = chat_locks.setdefault(chat_id, asyncio.Lock())
        async with lock:
            add_history(chat_id, "user", user_message)

            async with ChatActionSender(
                bot=message.bot,
                chat_id=chat_id,
                action="typing",
            ):
                answer = await generate_ai(chat_id)

            add_history(chat_id, "assistant", answer)

            for part in split_telegram_text(answer):
                await message.answer(part)

    except Exception:
        logger.exception("Ошибка обработки AI-сообщения в чате %s", chat_id)
        await message.answer(
            "Не получилось связаться с ИИ. Попробуй немного позже."
        )


# ---------------------------------------------------------------------
# Регистрация обработчиков
# ---------------------------------------------------------------------

def register_ai_handlers(dp: Dispatcher):
    dp.message.register(restart_ai, Command("restartai"))
    dp.message.register(stop_ai, Command("stopai"))
    dp.message.register(start_ai, Command("startai"))
    dp.message.register(limit_ai, Command("limitai"))
    dp.message.register(ai_handler, F.text)
