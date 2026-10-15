import asyncio
import logging
import sys
from typing import Optional

from aiogram import Bot

# Лимит текста сообщения в Telegram — 4096 символов.
TELEGRAM_MAX_LEN = 4000

_EXC_FORMATTER = logging.Formatter()

# Логгеры, записи которых НЕ пересылаем: aiogram — чтобы падение отправки не
# приводило к рекурсии (ошибка отправки логируется -> снова отправляется).
_SKIP_LOGGER_PREFIXES = ("aiogram", "telegram_log_handler")


class TelegramLogHandler(logging.Handler):
    """Пересылает записи лога в один Telegram-чат (админу).

    emit() вызывается из кода логирования и не должен блокировать цикл, поэтому
    записи кладутся в очередь, а отдельная задача-потребитель шлёт их ботом.
    """

    def __init__(self, bot: Bot, chat_id: int, level: int = logging.WARNING) -> None:
        super().__init__(level)
        self._bot = bot
        self._chat_id = chat_id
        self._queue: "asyncio.Queue[logging.LogRecord]" = asyncio.Queue()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._task = self._loop.create_task(self._worker(), name="telegram-log-worker")

    def emit(self, record: logging.LogRecord) -> None:
        if self._loop is None:
            return
        if record.name.startswith(_SKIP_LOGGER_PREFIXES):
            return
        try:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, record)
        except RuntimeError:
            # Цикл уже остановлен (шатдаун) — молча теряем запись.
            pass

    def _format_record(self, record: logging.LogRecord) -> str:
        text = f"{record.levelname} | {record.name}\n{record.getMessage()}"
        if record.exc_info:
            text += "\n" + _EXC_FORMATTER.formatException(record.exc_info)
        if len(text) > TELEGRAM_MAX_LEN:
            text = text[: TELEGRAM_MAX_LEN - 3] + "..."
        return text

    async def _worker(self) -> None:
        while True:
            record = await self._queue.get()
            try:
                await self._bot.send_message(self._chat_id, self._format_record(record))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — логгер не должен падать
                print(f"telegram log handler: send failed: {e}", file=sys.stderr)

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
