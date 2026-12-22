import logging
import os
import re

from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

from aihelp import close_database, init_database, register_ai_handlers


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger(__name__)

WEBHOOK_PATH = "/telegram/webhook"


async def health_check(_request: web.Request) -> web.Response:
    """Render health-check endpoint."""
    return web.json_response({"status": "ok"})


def create_app() -> web.Application:
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if not bot_token:
        raise RuntimeError("Не задана переменная BOT_TOKEN в Render.")

    # Render automatically provides RENDER_EXTERNAL_URL for Web Services.
    webhook_base_url = (
        os.getenv("WEBHOOK_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL", "")
    ).strip().rstrip("/")
    if not webhook_base_url:
        raise RuntimeError(
            "Не найден RENDER_EXTERNAL_URL. Укажи публичный HTTPS-адрес сервиса "
            "в переменной WEBHOOK_BASE_URL."
        )
    if not webhook_base_url.startswith("https://"):
        raise RuntimeError("WEBHOOK_BASE_URL должен начинаться с https://")

    webhook_secret = os.getenv("WEBHOOK_SECRET", "").strip()
    if not webhook_secret:
        raise RuntimeError(
            "Не задана переменная WEBHOOK_SECRET. Добавь её в Environment Render."
        )
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", webhook_secret):
        raise RuntimeError(
            "WEBHOOK_SECRET должен содержать от 1 до 256 символов: "
            "латинские буквы, цифры, дефис или подчёркивание."
        )

    try:
        port = int(os.getenv("PORT", "10000"))
    except ValueError as exc:
        raise RuntimeError("Переменная PORT должна быть числом.") from exc

    bot = Bot(token=bot_token)
    dp = Dispatcher()
    register_ai_handlers(dp)

    async def on_startup(bot: Bot) -> None:
        await init_database()
        webhook_url = f"{webhook_base_url}{WEBHOOK_PATH}"
        await bot.set_webhook(
            url=webhook_url,
            secret_token=webhook_secret,
            allowed_updates=dp.resolve_used_update_types(),
        )
        logger.info("Гэтсбик запущен; Telegram webhook установлен: %s", webhook_url)

    async def on_shutdown(_bot: Bot) -> None:
        close_database()
        logger.info("Соединение с базой данных закрыто")

    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    app = web.Application()
    app.router.add_get("/", health_check)
    app.router.add_get("/health", health_check)

    webhook_handler = SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=webhook_secret,
        handle_in_background=True,
    )
    webhook_handler.register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)

    app["port"] = port
    return app


if __name__ == "__main__":
    application = create_app()
    web.run_app(
        application,
        host="0.0.0.0",
        port=application["port"],
    )
