import logging
import asyncio
from datetime import datetime, timezone

from aiogram import Dispatcher
from audio import db, bot, logger, user_actioner
from broadcast import notify_resume_after_downtime
from config import ADMIN_CHAT_ID, LOG_TELEGRAM_LEVEL, DOWNTIME_NOTIFY_HOURS
from telegram_log_handler import TelegramLogHandler
from handlers import router as bot_handlers

dp = Dispatcher()

LAST_SHUTDOWN_STATE_KEY = "last_shutdown_ts"


async def _notify_if_long_downtime() -> None:
    last_ts = await user_actioner.get_state_value(LAST_SHUTDOWN_STATE_KEY)
    if last_ts is None:
        return
    downtime_seconds = datetime.now(timezone.utc).timestamp() - last_ts
    downtime_hours = downtime_seconds / 3600
    if downtime_hours < DOWNTIME_NOTIFY_HOURS:
        return
    logger.info(f"Бот не работал {downtime_hours:.1f} ч — рассылаю уведомление о возобновлении.")
    sent, failed = await notify_resume_after_downtime(int(downtime_hours))
    logger.info(f"Уведомление о возобновлении: отправлено {sent}, не доставлено {failed}")


async def _save_shutdown_time() -> None:
    try:
        now_ts = int(datetime.now(timezone.utc).timestamp())
        await user_actioner.set_state_value(LAST_SHUTDOWN_STATE_KEY, now_ts)
    except Exception as e:
        logger.warning(f"Не удалось сохранить время остановки бота: {e}")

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
        await _notify_if_long_downtime()
        await dp.start_polling(bot)
    finally:
        await _save_shutdown_time()
        await db.close()
        await log_handler.aclose()

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("Бот остановлен")
