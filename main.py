
import asyncio
import os

from aiogram import Bot, Dispatcher
from aihelp import init_database, register_ai_handlers


async def main():
    # Получаем токен Telegram
    bot_token = os.getenv("BOT_TOKEN")

    if not bot_token:
        raise RuntimeError("Не задана переменная BOT_TOKEN")

    bot = Bot(token=bot_token)
    dp = Dispatcher()

    # Инициализация базы данных
    await init_database()

    # Регистрация обработчиков
    register_ai_handlers(dp)

    print("Бот запущен")

    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
