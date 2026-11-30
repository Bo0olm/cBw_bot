import asyncio
import logging
import os
from pathlib import Path
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage

from database import init_db
from handlers.routes import router
from tron_checker import payment_watcher_loop

env_path = Path(__file__).resolve().parent / ".env"
load_dotenv(dotenv_path=env_path)


async def main():
    logging.basicConfig(level=logging.INFO)

    token = os.getenv("BOT_TOKEN")
    if not token:
        raise ValueError(f"BOT_TOKEN не найден в {env_path}")

    await init_db()

    storage = MemoryStorage()
    bot = Bot(
        token=token.strip(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )
    dp = Dispatcher(storage=storage)
    dp.include_router(router)

    watcher_task = asyncio.create_task(payment_watcher_loop(bot, storage))

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(
            bot,
            allowed_updates=["message", "callback_query", "chat_member"]
        )
    finally:
        watcher_task.cancel()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
