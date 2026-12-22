import asyncio
import logging
import os

from aiogram import Bot, Dispatcher
from aihelp import close_database, init_database, register_ai_handlers


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)


async def main():
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if not bot_token:
        raise RuntimeError("Не задана переменная BOT_TOKEN")

    bot = Bot(token=bot_token)
    dp = Dispatcher()

    try:
        await init_database()
        register_ai_handlers(dp)
        logging.getLogger(__name__).info("Гэтсбик запущен")
        await dp.start_polling(bot)
    finally:
        try:
            close_database()
        finally:
            await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
