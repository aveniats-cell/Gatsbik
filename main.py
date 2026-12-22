import asyncio
import os

from aiogram import Bot, Dispatcher
from aihelp import init_database, register_ai_handlers


async def main():
    bot_token = os.getenv("BOT_API")
    if not bot_token:
        raise RuntimeError("Не задана переменная BOT_API")

    bot = Bot(token=bot_token)
    dp = Dispatcher()

    await init_database()
    register_ai_handlers(dp)

    print("Бот запущен")

    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
