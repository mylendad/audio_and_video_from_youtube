import asyncio
import logging

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter

from audio import bot, user_actioner

logger = logging.getLogger(__name__)

BROADCAST_DELAY_SECONDS = 0.05

RESUME_MESSAGE_TEMPLATE = (
    "The bot is back online after a downtime of about {hours} hour(s).\n"
    "Thank you for your patience — you can send YouTube links again."
)


async def broadcast_text(text: str) -> tuple[int, int]:
    """Sends text to all registered users. Returns (sent, failed)."""
    users = await user_actioner.all_users()
    sent = 0
    failed = 0
    for user in users:
        try:
            await bot.send_message(user["chat_id"], text)
            sent += 1
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
            try:
                await bot.send_message(user["chat_id"], text)
                sent += 1
            except Exception:
                failed += 1
        except TelegramForbiddenError:
            failed += 1
        except Exception as e:
            logger.warning(f"Не удалось отправить сообщение пользователю {user['user_id']}: {e}")
            failed += 1
        await asyncio.sleep(BROADCAST_DELAY_SECONDS)
    logger.info(f"Рассылка завершена: отправлено {sent}, не доставлено {failed}")
    return sent, failed


async def notify_resume_after_downtime(downtime_hours: int) -> tuple[int, int]:
    text = RESUME_MESSAGE_TEMPLATE.format(hours=downtime_hours)
    return await broadcast_text(text)
