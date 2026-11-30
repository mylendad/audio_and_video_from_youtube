import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from aiogram import Router, F, types
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.utils.keyboard import ReplyKeyboardBuilder

from audio import (
    process_download,
    DownloadState,
    ensure_user_exists,
    is_user_subscribed,
    send_subscription_request,
    estimate_all_sizes,
    format_size,
    user_actioner,
    VideoUnavailableError,
)
from config import ADMIN_USER_ID, ADMIN_CHAT_ID
from broadcast import broadcast_text
from constants import FORMATS
from generate_cookies import export_youtube_cookies_to_txt
from redis_lock import get_all_locks

logger = logging.getLogger(__name__)
router = Router()

USERS_PAGE_SIZE = 10


class AdminState(StatesGroup):
    waiting_for_user_query = State()
    waiting_for_broadcast_text = State()


FORMAT_LABEL_TO_KEY = {
    cfg["label"]: key
    for key, cfg in FORMATS.items()
    if cfg.get("label")
}


def _format_label(key: str) -> str:
    return FORMATS[key].get("label") or f"/{key}"


async def _delete_quietly(message: types.Message) -> None:
    try:
        await message.delete()
    except Exception:
        pass


def _is_admin(user_id: int | None) -> bool:
    return user_id is not None and user_id == ADMIN_USER_ID


def _format_datetime(dt: datetime) -> str:
    return dt.strftime("%d.%m.%Y %H:%M:%S")


def _format_user(user: dict[str, Any]) -> str:
    username = user.get("username")
    handle = f"@{username}" if username else "без username"
    return (
        f"ID: {user['user_id']} | {handle}\n"
        f"chat_id: {user['chat_id']}\n"
        f"активность: {_format_datetime(user['last_updated_date'])}"
    )


def _admin_menu_markup() -> types.InlineKeyboardMarkup:
    return types.InlineKeyboardMarkup(inline_keyboard=[
        [
            types.InlineKeyboardButton(text="Пользователи", callback_data="admin_users_list:0"),
            types.InlineKeyboardButton(text="Статистика", callback_data="admin_users_stats"),
        ],
        [
            types.InlineKeyboardButton(text="Поиск пользователя", callback_data="admin_users_search"),
            types.InlineKeyboardButton(text="Блокировки", callback_data="admin_locks"),
        ],
        [
            types.InlineKeyboardButton(text="Рассылка", callback_data="admin_broadcast"),
        ],
    ])


def _users_page_markup(offset: int, total: int) -> types.InlineKeyboardMarkup:
    rows: list[list[types.InlineKeyboardButton]] = []
    nav: list[types.InlineKeyboardButton] = []
    if offset > 0:
        nav.append(types.InlineKeyboardButton(
            text="Назад", callback_data=f"admin_users_list:{max(0, offset - USERS_PAGE_SIZE)}"
        ))
    if offset + USERS_PAGE_SIZE < total:
        nav.append(types.InlineKeyboardButton(
            text="Вперёд", callback_data=f"admin_users_list:{offset + USERS_PAGE_SIZE}"
        ))
    if nav:
        rows.append(nav)
    rows.append([
        types.InlineKeyboardButton(text="Поиск", callback_data="admin_users_search"),
        types.InlineKeyboardButton(text="Статистика", callback_data="admin_users_stats"),
    ])
    rows.append([types.InlineKeyboardButton(text="В меню", callback_data="admin_menu")])
    return types.InlineKeyboardMarkup(inline_keyboard=rows)


async def _users_page(offset: int) -> tuple[str, types.InlineKeyboardMarkup]:
    total = await user_actioner.count_users()
    offset = max(0, offset)
    if total and offset >= total:
        offset = ((total - 1) // USERS_PAGE_SIZE) * USERS_PAGE_SIZE

    users = await user_actioner.list_users(USERS_PAGE_SIZE, offset)
    if not users:
        text = "Пользователей пока нет."
    else:
        end = offset + len(users)
        header = f"Пользователи {offset + 1}-{end} из {total}:"
        text = header + "\n\n" + "\n\n".join(_format_user(user) for user in users)
    return text, _users_page_markup(offset, total)


async def _show_admin_menu(message: types.Message) -> None:
    await message.answer("Админ-панель", reply_markup=_admin_menu_markup())


async def _edit_callback_message(
    callback: types.CallbackQuery,
    text: str,
    reply_markup: types.InlineKeyboardMarkup | None = None,
) -> None:
    if isinstance(callback.message, types.Message):
        try:
            await callback.message.edit_text(text, reply_markup=reply_markup)
            return
        except TelegramBadRequest as e:
            if "message is not modified" in str(e):
                return
            raise
    if callback.bot is not None:
        await callback.bot.send_message(callback.from_user.id, text, reply_markup=reply_markup)



@router.message(Command("health"))
async def healthcheck(message: types.Message) -> None:
    try:
        await message.answer("Бот работает.")
    except TelegramForbiddenError:
        from_user = message.from_user
        if from_user is not None:
            logger.warning(f"Bot is blocked by user {from_user.id}.")
        else:
            logger.warning("Bot is blocked by an unknown user.")


@router.message(Command("locks"))
async def list_locks(message: types.Message) -> None:
    from_user = message.from_user
    if from_user is None:
        logger.error("User information not available in message for list_locks.")
        return
    user_id = from_user.id
    if user_id != ADMIN_USER_ID:
        try:
            await message.answer("Нет доступа.")
        except TelegramForbiddenError:
            if from_user is not None:
                logger.warning(f"Bot is blocked by user {from_user.id}.")
            else:
                logger.warning("Bot is blocked by an unknown user.")
        return

    try:
        locks = get_all_locks()
        if not locks:
            await message.answer("Нет активных блокировок.")
        else:
            await message.answer("Активные блокировки:\n" + "\n".join(locks))
    except TelegramForbiddenError:
        logger.warning(f"Bot is blocked by user {user_id}.")


@router.message(Command("users"))
async def users_command(message: types.Message) -> None:
    from_user = message.from_user
    if not _is_admin(from_user.id if from_user else None):
        await message.answer("Нет доступа.")
        return
    await _show_admin_menu(message)


@router.callback_query(F.data == "admin_menu")
async def admin_menu_callback(callback: types.CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await _edit_callback_message(callback, "Админ-панель", _admin_menu_markup())
    await callback.answer()


@router.callback_query(F.data.startswith("admin_users_list:"))
async def admin_users_list_callback(callback: types.CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    assert callback.data is not None
    try:
        offset = int(callback.data.split(":", 1)[1])
    except (IndexError, ValueError):
        offset = 0
    try:
        text, markup = await _users_page(offset)
    except Exception as e:
        logger.error(f"Не удалось получить список пользователей: {e}", exc_info=True)
        await callback.answer("Ошибка при получении списка пользователей.", show_alert=True)
        return
    await _edit_callback_message(callback, text, markup)
    await callback.answer()


@router.callback_query(F.data == "admin_users_stats")
async def admin_users_stats_callback(callback: types.CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    try:
        now = datetime.now(timezone.utc)
        total = await user_actioner.count_users()
        active_day = await user_actioner.count_active_users(now - timedelta(days=1))
        active_week = await user_actioner.count_active_users(now - timedelta(days=7))
    except Exception as e:
        logger.error(f"Не удалось получить статистику пользователей: {e}", exc_info=True)
        await callback.answer("Ошибка при получении статистики.", show_alert=True)
        return
    text = (
        f"Всего пользователей: {total}\n"
        f"Активных за 24 часа: {active_day}\n"
        f"Активных за 7 дней: {active_week}"
    )
    markup = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="К списку", callback_data="admin_users_list:0")],
        [types.InlineKeyboardButton(text="В меню", callback_data="admin_menu")],
    ])
    await _edit_callback_message(callback, text, markup)
    await callback.answer()


@router.callback_query(F.data == "admin_users_search")
async def admin_users_search_callback(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await state.set_state(AdminState.waiting_for_user_query)
    markup = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="Отмена", callback_data="admin_menu")],
    ])
    await _edit_callback_message(callback, "Отправьте ID или username для поиска.", markup)
    await callback.answer()


@router.message(StateFilter(AdminState.waiting_for_user_query))
async def admin_users_search_message(message: types.Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        await state.clear()
        await message.answer("Нет доступа.")
        return
    query = (message.text or "").strip()
    if not query:
        await message.answer("Введите ID или username.")
        return
    await state.clear()
    try:
        users = await user_actioner.search_users(query)
    except Exception as e:
        logger.error(f"Не удалось найти пользователей по запросу {query}: {e}", exc_info=True)
        await message.answer("Ошибка при поиске пользователей.")
        return
    if not users:
        text = f"Пользователи по запросу «{query}» не найдены."
    else:
        text = f"Найдено пользователей: {len(users)}\n\n" + "\n\n".join(_format_user(u) for u in users)
    markup = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="Поиск ещё", callback_data="admin_users_search")],
        [types.InlineKeyboardButton(text="К списку", callback_data="admin_users_list:0")],
        [types.InlineKeyboardButton(text="В меню", callback_data="admin_menu")],
    ])
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data == "admin_broadcast")
async def admin_broadcast_callback(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await state.set_state(AdminState.waiting_for_broadcast_text)
    markup = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="Отмена", callback_data="admin_menu")],
    ])
    await _edit_callback_message(
        callback,
        "Отправьте текст для рассылки — он будет отправлен всем зарегистрированным пользователям.",
        markup,
    )
    await callback.answer()


@router.message(StateFilter(AdminState.waiting_for_broadcast_text))
async def admin_broadcast_message(message: types.Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None):
        await state.clear()
        await message.answer("Нет доступа.")
        return
    text = (message.text or "").strip()
    if not text:
        await message.answer("Текст рассылки не может быть пустым. Отправьте текст или нажмите «Отмена».")
        return
    await state.clear()
    try:
        status_message = await message.answer("Рассылка запущена...")
        sent, failed = await broadcast_text(text)
        await status_message.edit_text(f"Рассылка завершена: отправлено {sent}, не доставлено {failed}.")
    except Exception as e:
        logger.error(f"Не удалось выполнить рассылку: {e}", exc_info=True)
        await message.answer("Ошибка при выполнении рассылки.")


@router.callback_query(F.data == "admin_locks")
async def admin_locks_callback(callback: types.CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    try:
        locks = get_all_locks()
    except Exception as e:
        logger.error(f"Не удалось получить блокировки: {e}", exc_info=True)
        await callback.answer("Ошибка при получении блокировок.", show_alert=True)
        return
    text = "Активные блокировки:\n" + "\n".join(locks) if locks else "Нет активных блокировок."
    markup = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="В меню", callback_data="admin_menu")],
    ])
    await _edit_callback_message(callback, text, markup)
    await callback.answer()


@router.message(Command("check_subscription"))
async def check_subscription_command(message: types.Message) -> None:
    from_user = message.from_user
    if from_user is None:
        logger.error("User information not available in message for check_subscription_command.")
        return
    user_id = from_user.id
    try:
        if await is_user_subscribed(user_id):
            await message.answer("Вы подписаны на все каналы! Теперь вы можете скачивать видео.")
        else:
            await send_subscription_request(message.chat.id)
    except TelegramForbiddenError:
        if from_user is not None:
            logger.warning(f"Bot is blocked by user {from_user.id}. Cannot process check_subscription command.")
        else:
            logger.warning("Bot is blocked by an unknown user. Cannot process check_subscription command.")
          

@router.callback_query(F.data == "check_subscription_callback")
async def check_subscription_callback_handler(callback: types.CallbackQuery) -> None:
    from_user = callback.from_user
    if from_user is None:
        logger.error("User information not available in callback for check_subscription_callback_handler.")
        return
    user_id = from_user.id
    try:
        if await is_user_subscribed(user_id):
            if callback.message and isinstance(callback.message, types.Message):
                await callback.message.edit_text("Подписка подтверждена! Теперь вы можете скачивать видео.")
            else:
                await callback.answer("Подписка подтверждена!", show_alert=True)
            await callback.answer()
        else:
            await callback.answer("Вы ещё не подписались на все каналы!", show_alert=True)
    except TelegramForbiddenError:
        if from_user is not None:
            logger.warning(f"Bot is blocked by user {from_user.id}. Cannot process subscription callback.")
        else:
            logger.warning("Bot is blocked by an unknown user. Cannot process subscription callback.")


@router.message(Command("start"))
async def start_command(message: types.Message) -> None:
    from_user = message.from_user
    if from_user is None:
        logger.error("User information not available in message for start_command.")
        return
    user_id = from_user.id
    try:
        if not await ensure_user_exists(message):
            return
        
        if not await is_user_subscribed(user_id):
            await send_subscription_request(message.chat.id)
            return

        if from_user is not None:
            await message.answer(f"Привет, {from_user.first_name}! Отправь ссылку на видео или аудио.")
        else:
            await message.answer("Привет! Отправь ссылку на видео или аудио.")
    except TelegramForbiddenError:
        if from_user is not None:
            logger.warning(f"Bot is blocked by user {from_user.id}. Cannot process start command.")
        else:
            logger.warning("Bot is blocked by an unknown user. Cannot process start command.")


@router.message(F.text.regexp(r'https?://(?:www\.?youtube\.com/watch\?v=|youtu\.be/)["\w\-]+'))
async def handle_video_link(message: types.Message, state: FSMContext) -> None:
    from_user = message.from_user
    if from_user is None:
        logger.error("User information not available in message for handle_video_link.")
        return
    user_id = from_user.id
    try:
        wait_message = await message.answer("Пожалуйста подождите")

        if not await is_user_subscribed(user_id):
            await _delete_quietly(wait_message)
            await message.answer("Для скачивания необходимо подписаться на каналы.")
            await send_subscription_request(message.chat.id)
            return

        await state.set_state(DownloadState.waiting_for_format)
        await state.update_data(last_url=message.text)

        response = "Выберите качество:\n\n"
        try:
            sizes = await estimate_all_sizes(message.text)
        except VideoUnavailableError as e:
            await state.clear()
            await _delete_quietly(wait_message)
            await message.answer(str(e))
            return
        except TelegramForbiddenError:
            raise
        except Exception as e:
            logger.warning(f"Не удалось оценить размеры: {e}")
            sizes = {}

        for format_key in FORMATS:
            size = sizes.get(format_key, 0)
            label = _format_label(format_key)

            if size > 0:
                size_str = format_size(int(size))
                response += f"{label} - {size_str}\n"
            else:
                response += f"{label}\n"

        builder = ReplyKeyboardBuilder()
        for format_key in FORMATS.keys():
            builder.add(types.KeyboardButton(text=_format_label(format_key)))
        builder.adjust(3)

        await message.answer(response, reply_markup=builder.as_markup(resize_keyboard=True))
        await _delete_quietly(wait_message)
    except TelegramForbiddenError:
        if from_user is not None:
            logger.warning(f"Bot is blocked by user {from_user.id}. Cannot process video link.")
        else:
            logger.warning("Bot is blocked by an unknown user. Cannot process video link.")


async def _handle_format_choice(message: types.Message, state: FSMContext, format_key: str) -> None:
    from_user = message.from_user
    if from_user is None:
        logger.error("User information not available in message for format selection.")
        return
    user_id = from_user.id
    try:
        user_data = await state.get_data()
        url = user_data.get("last_url")

        if not url:
            await message.answer("Сначала отправьте ссылку на видео.")
            return

        await process_download(message, format_key, state)

        # Ссылку не стираем: после загрузки можно сразу жать другое качество.
        # Сбрасываем только состояние, данные (last_url) остаются в FSM.
        await state.set_state(None)
    except TelegramForbiddenError:
        if from_user is not None:
            logger.warning(f"Bot is blocked by user {from_user.id}, download process aborted.")
        else:
            logger.warning("Bot is blocked by an unknown user, download process aborted.")


@router.message(Command(*FORMATS.keys()))
async def handle_format_command(message: types.Message, state: FSMContext) -> None:
    assert message.text is not None
    format_key = message.text[1:]
    if format_key not in FORMATS:
        await message.answer("Неверный формат.")
        return
    await _handle_format_choice(message, state, format_key)


@router.message(F.text.in_(set(FORMAT_LABEL_TO_KEY)))
async def handle_format_label(message: types.Message, state: FSMContext) -> None:
    if message.text is None:
        return
    format_key = FORMAT_LABEL_TO_KEY.get(message.text)
    if format_key:
        await _handle_format_choice(message, state, format_key)
