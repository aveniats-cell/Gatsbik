import os
import json
import libsql_client

_client = None


def _db_url():
    url = os.getenv("TURSO_URL", "").strip()
    if not url:
        raise RuntimeError("Не задан TURSO_URL.")
    # Используем HTTPS вместо WebSocket: libsql:// в libsql-client
    # автоматически превращается в wss://, а на этом endpoint handshake
    # возвращает HTTP 400. HTTPS-транспорт поддерживается тем же SDK.
    if url.startswith("libsql://"):
        url = "https://" + url[len("libsql://"): ]
    elif url.startswith("wss://"):
        url = "https://" + url[len("wss://"): ]
    elif url.startswith("ws://"):
        url = "http://" + url[len("ws://"): ]
    return url


async def _get_client():
    global _client
    if _client is None:
        token = os.getenv("TURSO_API", "").strip()
        if not token:
            raise RuntimeError("Не задан TURSO_API (auth token Turso).")
        _client = libsql_client.create_client(_db_url(), auth_token=token)
    return _client


async def _execute(sql, args=()):
    client = await _get_client()
    return await client.execute(sql, list(args))


async def init_db():
    statements = [
        """CREATE TABLE IF NOT EXISTS pr_tasks (
            id TEXT PRIMARY KEY,
            owner_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            delete_mode TEXT NOT NULL,
            delete_at TEXT,
            buttons_json TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""",
        """CREATE TABLE IF NOT EXISTS pr_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            chat_id INTEGER NOT NULL,
            chat_title TEXT NOT NULL,
            message_id INTEGER NOT NULL,
            FOREIGN KEY(task_id) REFERENCES pr_tasks(id)
        )""",
        """CREATE TABLE IF NOT EXISTS bot_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )""",
    ]
    for statement in statements:
        await _execute(statement)


async def create_task(task_id, owner_id, delete_mode, delete_at, buttons, sent_messages):
    await _execute(
        """INSERT INTO pr_tasks
           (id, owner_id, status, delete_mode, delete_at, buttons_json)
           VALUES (?, ?, 'active', ?, ?, ?)""",
        (task_id, owner_id, delete_mode, delete_at, json.dumps(buttons, ensure_ascii=False)),
    )
    for item in sent_messages:
        await _execute(
            """INSERT INTO pr_messages (task_id, chat_id, chat_title, message_id)
               VALUES (?, ?, ?, ?)""",
            (task_id, item["chat_id"], item["chat_title"], item["message_id"]),
        )


async def list_tasks():
    result = await _execute(
        """SELECT t.id, t.delete_mode, t.delete_at, COUNT(m.id) AS message_count
           FROM pr_tasks t LEFT JOIN pr_messages m ON m.task_id=t.id
           WHERE t.status='active'
           GROUP BY t.id ORDER BY t.created_at DESC"""
    )
    return [
        {"id": r[0], "delete_mode": r[1], "delete_at": r[2], "message_count": r[3]}
        for r in result.rows
    ]


async def list_timed_tasks():
    result = await _execute(
        """SELECT id, delete_at FROM pr_tasks
           WHERE status='active' AND delete_mode='timed' AND delete_at IS NOT NULL"""
    )
    return [{"id": r[0], "delete_at": r[1]} for r in result.rows]


async def get_task(task_id):
    result = await _execute(
        "SELECT id, status FROM pr_tasks WHERE id=?", (task_id,)
    )
    if not result.rows:
        return None
    messages = await _execute(
        "SELECT chat_id, chat_title, message_id FROM pr_messages WHERE task_id=?",
        (task_id,),
    )
    return {
        "id": result.rows[0][0],
        "status": result.rows[0][1],
        "messages": [
            {"chat_id": r[0], "chat_title": r[1], "message_id": r[2]}
            for r in messages.rows
        ],
    }


async def get_task_messages(task_id):
    result = await _execute(
        "SELECT chat_id, chat_title, message_id FROM pr_messages WHERE task_id=?",
        (task_id,),
    )
    return [
        {"chat_id": r[0], "chat_title": r[1], "message_id": r[2]}
        for r in result.rows
    ]


async def mark_task_deleted(task_id):
    await _execute("UPDATE pr_tasks SET status='deleted' WHERE id=?", (task_id,))


async def get_setting(key, default=None):
    result = await _execute(
        "SELECT value FROM bot_settings WHERE key=?",
        (key,),
    )
    return result.rows[0][0] if result.rows else default


async def set_setting(key, value):
    await _execute(
        """INSERT INTO bot_settings (key, value) VALUES (?, ?)
           ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
        (key, str(value)),
    )


async def delete_setting(key):
    await _execute("DELETE FROM bot_settings WHERE key=?", (key,))
