import logging
import asyncio

from aiogram import Dispatcher
from audio import db, bot, logger
from config import ADMIN_CHAT_ID, LOG_TELEGRAM_LEVEL
from telegram_log_handler import TelegramLogHandler
from handlers import router as bot_handlers

dp = Dispatcher()

async def main():
    dp.include_router(bot_handlers)

    # WARNING/ERROR уходят только админу (ADMIN_CHAT_ID), никому больше.
    log_handler = TelegramLogHandler(
        bot, ADMIN_CHAT_ID, level=getattr(logging, LOG_TELEGRAM_LEVEL.upper(), logging.WARNING)
    )
    logging.getLogger().addHandler(log_handler)
    log_handler.start()

    logger.info("Бот запущен!")
    try:    
        await db.connect()
        await db.init_db()
    except Exception as e:
        logger.critical(f"Ошибка подключения к БД: {e}")
        await log_handler.aclose()
        return

    try:
        await dp.start_polling(bot)
    finally:
        await db.close()
        await log_handler.aclose()

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("Бот остановлен")
