import asyncio
import glob
import logging
import mimetypes
import os
import re
import shutil
import time
from datetime import datetime, timezone
from ipaddress import AddressValueError, ip_address
from typing import Any, cast
from urllib.parse import urlparse

# import aiohttp
from aiogram import Bot, types
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from yt_dlp import YoutubeDL

from clients import AsyncPostgresClient, AsyncUserActioner, get_storage_client
from config import (
    BOT_API_URL,
    COOKIE_FILE,
    DB_DSN,
    REQUIRED_CHANNELS,
    STORAGE_UPLOAD_ENABLED,
    TOKEN,
)
from constants import FORMATS
from redis_lock import acquire_user_lock, release_user_lock
from web_server import public_file_server

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

# Лимит размера файла для прямой отправки (49 МБ для надежности).
# С локальным Telegram Bot API сервером (--local) лимит вырастает до ~2 ГБ.
MAX_FILE_SIZE = 49 * 1024 * 1024
DIRECT_SEND_LIMIT = int(1900 * 1024 * 1024) if BOT_API_URL else MAX_FILE_SIZE


if BOT_API_URL:
    session = AiohttpSession(api=TelegramAPIServer.from_base(BOT_API_URL, is_local=True))
    bot = Bot(token=TOKEN, session=session)
    logger.info(f"Бот подключен к локальному Telegram Bot API: {BOT_API_URL}")
else:
    bot = Bot(token=TOKEN)

db = AsyncPostgresClient(dsn=DB_DSN)
user_actioner = AsyncUserActioner(db)


class DownloadState(StatesGroup):
    waiting_for_format = State()


# async def debug_url(url: str):
#     logger.info(f"--- DEBUGGING URL: {url} ---")
#     try:
#         async with aiohttp.ClientSession() as session:
#             async with session.get(url) as response:
#                 logger.info(f"DEBUG: Status: {response.status}")
#                 logger.info("DEBUG: Headers:")
#                 for key, value in response.headers.items():
#                     logger.info(f"  {key}: {value}")
#
#                 content_preview = await response.content.read(512)
#                 logger.info(f"DEBUG: Content Preview (first 512 bytes): {content_preview.decode('utf-8', errors='ignore')}")
#     except Exception as e:
#         logger.error(f"DEBUG: Error while fetching URL: {e}", exc_info=True)
#     logger.info("--- END DEBUGGING ---")


def format_size(size_bytes: int) -> str:
    if size_bytes == 0:
        return "0 Б"

    units = ("Б", "КБ", "МБ", "ГБ")
    i = 0
    size = size_bytes

    while size >= 1024 and i < len(units) - 1:
        size /= 1024
        i += 1

    return f"{size:.2f} {units[i]}"


def is_youtube_url(url: str) -> bool:
    """Проверяет, является ли URL действительным YouTube-URL и предотвращает попытки SSRF."""
    youtube_regex = (
        r"(https?://)?(www\.)?"
        r"(youtube|youtu|youtube-nocookie)\.(com|be)/"
        r"(watch\?v=|embed/|v/|.+\?v=)?([^&=%\?]{11})"
    )

    if not re.match(youtube_regex, url):
        return False

    parsed_url = urlparse(url)

    # Запрещаем схему file://
    if parsed_url.scheme == "file":
        logger.warning(f"Попытка SSRF обнаружена: схема file:// в URL {url}")
        return False

    # Проверяем, является ли хост IP-адресом
    try:
        # Пытаемся преобразовать hostname в IP-адрес
        hostname_ip = ip_address(parsed_url.hostname)

        # Запрещаем приватные IP-адреса (RFC 1918)
        if hostname_ip.is_private:
            logger.warning(
                f"Попытка SSRF обнаружена: приватный IP-адрес {parsed_url.hostname} в URL {url}"
            )
            return False
        # Запрещаем loopback-адреса (127.0.0.1)
        if hostname_ip.is_loopback:
            logger.warning(
                f"Попытка SSRF обнаружена: loopback IP-адрес {parsed_url.hostname} в URL {url}"
            )
            return False
        # Запрещаем IP-адрес метаданных облака
        if str(hostname_ip) == "169.254.169.254":
            logger.warning(
                f"Попытка SSRF обнаружена: IP-адрес метаданных облака {parsed_url.hostname} в URL {url}"
            )
            return False
    except (ValueError, AddressValueError):
        # Если hostname не является IP-адресом, продолжаем. Это ожидаемое поведение для доменных имен.

        pass

    except AttributeError:
        # hostname может быть None для некоторых некорректных URL, в этом случае пусть обрабатывает оригинальное регулярное выражение.
        pass

    return True


DOWNLOAD_TIMEOUT_SECONDS = 600  # 10 минут на скачивание/извлечение информации
DOWNLOAD_ATTEMPTS = 4  # YouTube выдаёт "мёртвые" ссылки (403) - лечится перевыдачей

RETRIABLE_DOWNLOAD_ERRORS = (
    "HTTP Error 403",
    "HTTP Error 429",
    "HTTP Error 5",
    "Connection reset",
    "Connection aborted",
    "timed out",
    "IncompleteRead",
    "Remote end closed",
)


def is_retriable_download_error(e: Exception) -> bool:
    """Мёртвая ссылка от YouTube лечится только новой ссылкой - повторяем загрузку."""
    message = str(e)
    return any(marker in message for marker in RETRIABLE_DOWNLOAD_ERRORS)


class VideoUnavailableError(Exception):
    """Ожидаемая ошибка доступа: текст уже готов для показа пользователю."""


VIDEO_UNAVAILABLE_REASONS: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("members-only", "members only", "join this channel"),
        "Это видео доступно только участникам канала. "
        "YouTube закрывает его для всех, у кого нет активного членства в этом канале, "
        "поэтому бот не может его скачать.",
    ),
    (
        ("private video", "this video is private"),
        "Это приватное видео. YouTube не отдаёт его без специального доступа, "
        "поэтому скачать его нельзя.",
    ),
    (
        (
            "sign in to confirm your age",
            "age-restricted",
            "age restricted",
            "inappropriate for some users",
        ),
        "Это видео с возрастным ограничением. YouTube требует вход в аккаунт, "
        "поэтому бот не может его скачать без подходящих куки.",
    ),
    (
        ("video unavailable", "this video is unavailable", "has been removed", "was removed"),
        "Видео недоступно: возможно, оно удалено, скрыто или заблокировано в регионе.",
    ),
    (
        ("not available in your country", "blocked it in your country"),
        "Видео заблокировано в регионе, где находится сервер бота, поэтому скачать его нельзя.",
    ),
    (
        ("copyright", "blocked on copyright grounds"),
        "Видео заблокировано по авторским правам и недоступно для скачивания.",
    ),
)


def describe_video_error(e: Exception) -> str | None:
    """Возвращает понятное пользователю объяснение или None для прочих ошибок."""
    message = str(e).lower()
    for markers, reason in VIDEO_UNAVAILABLE_REASONS:
        if any(marker in message for marker in markers):
            return reason
    return None


def cookie_file_option() -> dict:
    """
    Возвращает опции yt-dlp для cookie-файла только если он существует и доступен
    для записи (yt-dlp записывает в него обновлённые куки и жёстко падает, если
    файл не доступен для записи). Иначе работает анонимно.
    """
    if os.path.exists(COOKIE_FILE) and os.access(COOKIE_FILE, os.W_OK):
        return {"cookiefile": COOKIE_FILE}
    logger.warning(
        f"Cookie-файл {COOKIE_FILE} отсутствует или не доступен для записи, работаю без куки."
    )
    return {}


def format_estimated_size(f: dict) -> float:
    """Оценка размера формата: filesize, иначе tbr * duration / 8."""
    filesize = f.get("filesize") or f.get("filesize_approx")
    if filesize:
        return float(filesize)
    tbr = f.get("tbr") or 0.0
    duration = f.get("duration") or 1.0
    return (tbr * 1000 * duration) / 8


async def estimate_all_sizes(url: str) -> dict[str, float]:
    """
    Размеры ВСЕХ форматов за ОДИН extract_info (нужен размер:
    без него каждый из 7 форматов гонял отдельный extract и триггерил
    HTTP 403 / rate-limit).
    """
    ydl_opts = {
        "quiet": True,
        "simulate": True,
        "format": "bestvideo+bestaudio/best",
        **cookie_file_option(),
        "remote_components": ["ejs:github"],
        "retries": 2,
        "fragment_retries": 2,
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "restrictfilenames": True,  # Ограничение имен файлов
    }

    info: dict[str, Any] = {}
    try:
        async with asyncio.timeout(DOWNLOAD_TIMEOUT_SECONDS):
            with YoutubeDL(ydl_opts) as ydl:  # type: ignore
                info = cast(
                    dict[str, Any], await asyncio.to_thread(ydl.extract_info, url, download=False)
                )
    except asyncio.TimeoutError:
        logger.error(f"Таймаут оценки размера для URL: {url}")
        return {}
    except Exception as e:
        reason = describe_video_error(e)
        if reason is not None:
            logger.warning(f"Видео недоступно для оценки размера {url}: {e}")
            raise VideoUnavailableError(reason) from e
        logger.error(f"Ошибка оценки размера: {e}")
        return {}

    formats = info.get("formats") or []
    duration = info.get("duration") or 1.0
    for f in formats:
        f.setdefault("duration", duration)

    def is_audio(f: dict) -> bool:
        return f.get("audio_ext") not in (None, "none") or f.get("acodec") not in (None, "none")

    def is_video(f: dict) -> bool:
        return f.get("video_ext") not in (None, "none") or f.get("vcodec") not in (None, "none")

    def video_candidates(prefer_h264: bool = False) -> list[dict]:
        cands = [f for f in formats if is_video(f) and not is_audio(f)]
        if prefer_h264:
            h264_cands = [f for f in cands if (f.get("vcodec") or "").startswith(("avc1", "h264"))]
            if h264_cands:
                return h264_cands
        return cands

    def best_size(cands: list[dict]) -> float:
        return max((format_estimated_size(f) for f in cands), default=0.0)

    audio_cands = [f for f in formats if is_audio(f) and not is_video(f)]
    audio_size = best_size(audio_cands)

    sizes: dict[str, float] = {}
    for key, cfg in FORMATS.items():
        selector = cfg["format"]  # type: ignore[index]
        if "bestvideo" in selector:
            height_match = re.search(r"height<=(\d+)", selector)
            height = int(height_match.group(1)) if height_match else 720
            vids = [
                f
                for f in video_candidates("vcodec^=avc1" in selector)
                if (f.get("height") or 0) <= height
            ]
            video_size = best_size(vids)
            fallback_size = best_size([f for f in formats if is_video(f)]) if not vids else 0.0
            sizes[key] = video_size + (audio_size if video_size else fallback_size)  # type: ignore[index]
        else:
            sizes[key] = audio_size  # type: ignore[index]
    return sizes


async def send_subscription_request(chat_id: int):
    """
    Sends a message with inline buttons for required channel subscriptions.
    If no valid channels are configured, this function does nothing.
    """
    channel_buttons = []
    for channel in REQUIRED_CHANNELS:
        channel_name = channel.strip()
        url_username = channel_name.lstrip("@")
        # Ensure we have a non-empty username for the URL to be valid
        if url_username:
            channel_buttons.append(
                types.InlineKeyboardButton(
                    text=f"Подписаться на {channel_name}", url=f"https://t.me/{url_username}"
                )
            )

    # If there are no valid channels to subscribe to, do not send the message.
    if not channel_buttons:
        logger.info("Subscription request skipped: no valid REQUIRED_CHANNELS are set.")
        return

    # Build the keyboard with one button per row for channels
    keyboard_rows = [[button] for button in channel_buttons]
    # Add the "check" button on the final row
    keyboard_rows.append(
        [
            types.InlineKeyboardButton(
                text="Я подписался", callback_data="check_subscription_callback"
            )
        ]
    )

    markup = types.InlineKeyboardMarkup(inline_keyboard=keyboard_rows)
    await bot.send_message(
        chat_id, "Для использования бота необходимо подписаться на каналы:", reply_markup=markup
    )


async def ensure_user_exists(message_or_query: types.Message | types.CallbackQuery) -> bool:
    from_user = message_or_query.from_user
    if from_user is None:
        logger.error("User information not available.")
        return False
    user_id = from_user.id
    user = await user_actioner.get_user(user_id)

    if user is not None:
        return True

    if await is_user_subscribed(user_id):
        username = from_user.username or ""
        chat_id: int
        if isinstance(message_or_query, types.CallbackQuery):
            if message_or_query.message is None:
                logger.error("Message not available in CallbackQuery.")
                return False
            chat_id = message_or_query.message.chat.id
        else:
            chat_id = message_or_query.chat.id
        now = datetime.now(timezone.utc)

        try:
            await user_actioner.create_user(user_id, username, chat_id, now)
            logger.info(f"Авторегистрация пользователя: {user_id}")
            return True
        except Exception as e:
            logger.error(f"Ошибка авторегистрации {user_id}: {e}")

    if isinstance(message_or_query, types.CallbackQuery):
        if message_or_query.message is not None:
            await message_or_query.message.answer(
                "Для использования бота:\n1. Подпишитесь на каналы\n2. Нажмите /start"
            )
        else:
            logger.warning("Cannot answer callback query without a message.")
            await message_or_query.answer(
                "Для использования бота:\n1. Подпишитесь на каналы\n2. Нажмите /start",
                show_alert=True,
            )
    else:
        await message_or_query.answer(
            "Для использования бота:\n1. Подпишитесь на каналы\n2. Нажмите /start"
        )

    return False


async def is_user_subscribed(user_id: int) -> bool:
    """Checks if the user is subscribed to all required channels."""
    # Skip check if the list is not defined or contains only empty strings
    if not REQUIRED_CHANNELS or not any(c.strip() for c in REQUIRED_CHANNELS):
        return True

    for channel in REQUIRED_CHANNELS:
        channel_name = channel.strip()
        if not channel_name:
            continue  # Skip any empty entries in the list

        try:
            async with asyncio.timeout(10):  # 10 секунд таймаут
                member = await bot.get_chat_member(chat_id=channel_name, user_id=user_id)
        except asyncio.TimeoutError:
            logger.warning(f"Таймаут при проверке канала {channel_name}")
            return False
        except Exception as e:
            logger.warning(f"Ошибка при проверке подписки на {channel_name}: {e}")
            # If we can't check one channel, we assume failure for security.
            return False
    return True


async def process_download(message: types.Message, format_key: str, state: FSMContext):
    from_user = message.from_user
    if from_user is None:
        logger.error("User information not available in message for process_download.")
        return
    user_id = from_user.id
    chat_id = message.chat.id

    if not await ensure_user_exists(message):
        return

    user_data = await state.get_data()
    url = user_data.get("last_url")

    if not url:
        await message.answer("Сначала отправьте ссылку на видео.")
        return

    if not is_youtube_url(url):
        await message.answer("Пожалуйста, отправьте действительную ссылку на YouTube.")
        return

    format_config = FORMATS.get(format_key)
    if not format_config:
        await message.answer("Неподдерживаемый формат.")
        return

    if not await is_user_subscribed(user_id):
        await message.answer("Для скачивания необходимо подписаться на каналы.")
        await send_subscription_request(chat_id)
        return

    if not acquire_user_lock(user_id):
        await message.answer(" У вас уже выполняется загрузка. Пожалуйста, подождите.")
        return

    try:
        await user_actioner.update_date(user_id, datetime.now(timezone.utc))
    except Exception as e:
        logger.warning(f" Не удалось обновить дату для пользователя {user_id}: {e}")

    status_message = await message.answer("Пожалуйста, подождите...")

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    work_dir = f"temp_{user_id}_{timestamp}"
    os.makedirs(work_dir, exist_ok=True)
    output_template = os.path.join(work_dir, "%(title).100s.%(ext)s")
    final_path = None

    last_update_time = 0
    loop = asyncio.get_running_loop()

    async def edit_status_message(text: str):
        try:
            await status_message.edit_text(text)
        except TelegramBadRequest as e:
            if "message is not modified" not in str(e):
                logger.warning(f"Could not edit progress message: {e}")
        except Exception as e:
            logger.warning(f"Could not edit progress message: {e}")

    def progress_hook(d):
        nonlocal last_update_time
        if d["status"] == "downloading":
            current_time = time.time()
            if current_time - last_update_time < 5:
                return

            percent_str = d.get("_percent_str", "0.0%").strip()
            speed_str = d.get("_speed_str", "N/A").strip()
            eta_str = d.get("_eta_str", "N/A").strip()

            text = f" Загрузка: {percent_str} | Скорость: {speed_str} | ETA: {eta_str}"
            asyncio.run_coroutine_threadsafe(edit_status_message(text), loop)
            last_update_time = current_time

        elif d["status"] == "finished":
            asyncio.run_coroutine_threadsafe(
                edit_status_message(" Загрузка завершена, обработка..."), loop
            )

    ydl_opts = {
        "outtmpl": output_template,
        "quiet": True,
        "format": format_config["format"],
        "buffersize": 1024 * 1024 * 16,
        "http_chunk_size": 1048576,
        "continuedl": True,
        "noprogress": True,
        "verbose": False,
        **cookie_file_option(),
        "remote_components": ["ejs:github"],
        "retries": 5,
        "fragment_retries": 5,
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "progress_hooks": [progress_hook],
    }

    if "postprocessors" in format_config:  # type: ignore[operator]
        ydl_opts["postprocessors"] = format_config["postprocessors"]  # type: ignore[index]
        ydl_opts["keepvideo"] = True

    if format_config.get("send_method") == "send_video":  # type: ignore[union-attr]
        # Склеенные потоки всегда собираем в mp4: mp4/h264 Telegram играет
        # штатным плеером, webm/AV1 приходится открывать сторонним.
        ydl_opts["merge_output_format"] = "mp4"

    info: dict[str, Any] = {}  # Объявляем info здесь
    try:
        logger.info(f"Начало обработки: {url}")
        logger.info(f"Формат: {format_key}")
        logger.info(f"Параметры: {format_config}")

        # YouTube примерно в трети случаев выдаёт ссылку, которая отдаёт 403
        # уже на втором чанке (при этом первая десятка мегабайт проходит).
        # Помогает только новый extract_info: ссылка перевыдаётся, а уже
        # скачанное докачивается из .part (continuedl).
        for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
            try:
                async with asyncio.timeout(DOWNLOAD_TIMEOUT_SECONDS):
                    with YoutubeDL(ydl_opts) as ydl:  # type: ignore
                        info = cast(dict[str, Any], await asyncio.to_thread(ydl.extract_info, url))
                break
            except Exception as e:
                if attempt == DOWNLOAD_ATTEMPTS or not is_retriable_download_error(e):
                    raise
                delay = 10 * attempt
                logger.warning(
                    f"Ошибка загрузки (попытка {attempt}/{DOWNLOAD_ATTEMPTS}), "
                    f"повтор через {delay} c: {e}"
                )
                await edit_status_message(
                    f" YouTube оборвал соединение, повторяю ({attempt}/{DOWNLOAD_ATTEMPTS - 1})..."
                )
                await asyncio.sleep(delay)

        # url = None # Удаляем эту строку
        logger.info(f"Информация о видео: {info.get('title')}")
        logger.info(f"Расширение: {info.get('ext')}")
        if "requested_downloads" in info and info["requested_downloads"]:  # type: ignore[index]
            logger.info(f"Запрошенные загрузки: {info['requested_downloads'][0]}")

        candidates = [
            path
            for path in glob.glob(os.path.join(work_dir, "*"))
            if os.path.isfile(path)
            and not re.search(r"\.f\d+\.", path)
            and not path.endswith((".part", ".ytdl"))
        ]
        logger.info(f"Найденные файлы: {candidates}")

        expected_ext = format_config.get("extension") or info.get("ext")
        if expected_ext:
            ext_candidates = [
                path for path in candidates if path.lower().endswith(f".{expected_ext.lower()}")
            ]
            if ext_candidates:
                candidates = ext_candidates
            elif "postprocessors" in format_config:
                candidates = []

        if candidates:
            final_path = max(candidates, key=os.path.getmtime)
            logger.info(f"Выбран файл: {final_path}")

        if not final_path or not os.path.exists(final_path):
            raise FileNotFoundError(f"Файл не найден после скачивания: {final_path}")

        file_size = os.path.getsize(final_path)
        logger.info(f"Финальный путь: {final_path}, размер: {file_size} байт")

        if file_size <= DIRECT_SEND_LIMIT:
            logger.info("Файл в пределах лимита прямой отправки, отправка напрямую.")
            fs_file = types.FSInputFile(final_path)
            if format_config["send_method"] == "send_audio":  # type: ignore[index]
                await message.answer_audio(fs_file)
            elif format_config["send_method"] == "send_video":  # type: ignore[index]
                await message.answer_video(fs_file)
            else:
                await message.answer_document(fs_file)
        else:
            if STORAGE_UPLOAD_ENABLED:
                logger.info(
                    "Файл больше лимита прямой отправки, загрузка на удаленное хранилище для получения ссылки."
                )
                await status_message.edit_text("Загрузка большого файла на сервер...")

                try:
                    public_url = await get_storage_client().upload_file(final_path)
                    logger.info(f"Файл загружен, получен URL: {public_url}")

                    await status_message.edit_text("Отправка ссылки на файл...")
                    await message.answer(
                        f"Файл слишком большой для автоматической отправки.\n\n"
                        f"Вы можете скачать его по прямой ссылке:\n"
                        f"{public_url}"
                    )

                    await status_message.delete()

                except Exception as e:
                    logger.error(f"Ошибка при обработке большого файла: {e}", exc_info=True)
                    await message.answer(f"Не удалось обработать большой файл. Ошибка: {e}")
                    # Ошибку не перевыбрасываем, чтобы выполнился блок finally для очистки,
                    # но пользователь уже уведомлен.
            else:
                logger.info("Файл > 50 МБ. Публикация через собственный веб-сервер.")
                await status_message.edit_text("Загрузка большого файла на сервер...")

                try:
                    content_type = mimetypes.guess_type(final_path)[0] or "application/octet-stream"
                    async with public_file_server(
                        final_path, content_type=content_type
                    ) as public_url:
                        await status_message.edit_text("Отправка ссылки на файл...")
                        await message.answer(
                            f"Файл слишком большой для автоматической отправки.\n\n"
                            f"Вы можете скачать его по прямой ссылке:\n"
                            f"{public_url}"
                        )
                    await status_message.delete()

                except Exception as e:
                    logger.error(f"Ошибка при обработке большого файла: {e}", exc_info=True)
                    await message.answer(f"Не удалось обработать большой файл. Ошибка: {e}")
                    # Ошибку не перевыбрасываем, чтобы выполнился блок finally для очистки,
                    # но пользователь уже уведомлен.

    except TelegramForbiddenError:
        logger.warning(f"Bot is blocked by user {user_id}. Aborting download process.")
        await state.clear()

    except Exception as e:
        reason = describe_video_error(e)
        if reason is not None:
            # Ожидаемое ограничение YouTube, а не сбой бота: не шлём админу
            # многокилобайтный traceback и не пугаем пользователя стектрейсом.
            logger.warning(f"Видео недоступно при скачивании: {e}")
            error_message = reason
        else:
            logger.error(f"Ошибка при скачивании/отправке: {e}", exc_info=True)
            error_message = f"Произошла ошибка: {str(e)}"

            if "File not found" in str(e):
                error_message += (
                    "\n\nФайл не был создан после обработки. Возможно, проблема с конвертацией."
                )
            elif "HTTP Error 403" in str(e):
                error_message += (
                    "\n\nYouTube разрывает соединение с этого сервера и выдаёт битые ссылки. "
                    "Попробуйте ещё раз или позже - обычно помогает повторная попытка."
                )
            elif "Unable to download webpage" in str(e):
                error_message += (
                    "\n\nОшибка доступа к видео. Проверьте ссылку или попробуйте позже."
                )

        try:
            await message.answer(error_message)
        except TelegramForbiddenError:
            logger.warning(f"Bot is blocked by user {user_id}. Could not send final error message.")

        # Ссылку сохраняем: после ошибки пользователь может сразу повторить
        # загрузку в другом качестве, не отправляя ссылку заново.
        await state.set_state(None)

    finally:
        try:
            await status_message.delete()
        except Exception:
            pass

        release_user_lock(user_id)
        if work_dir and os.path.isdir(work_dir):
            try:
                shutil.rmtree(work_dir)
                logger.info(f"Удален временный каталог: {work_dir}")
            except Exception as e:
                logger.warning(f"Ошибка удаления временного каталога {work_dir}: {e}")
