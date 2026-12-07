import logging
from datetime import datetime, timedelta, timezone
from html import escape
from aiogram import Router, F, Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message
from aiogram.filters import Command

from ..config import config
from ..keyboards.menus import (
    get_admin_menu_keyboard, get_main_menu_keyboard,
    get_settings_exchange_keyboard, get_settings_input_keyboard,
)
from ..services.bybit_session_update import BybitUpdateError, current_session_info, replace_bybit_session
from ..utils.storage import WhitelistStorage, BannedSellersStorage

from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from .access import AccessMiddleware
from .screens import show_callback_screen, show_screen

router = Router()
router.message.outer_middleware(AccessMiddleware(admin_only=True))
router.callback_query.outer_middleware(AccessMiddleware(admin_only=True))
logger = logging.getLogger(__name__)
storage = WhitelistStorage()
banned_storage = BannedSellersStorage()

# Текст приглашения, которое получит пользователь при выдаче доступа
INVITE_TEXT = (
    "🎉 <b>Вам предоставлен доступ!</b>\n\n"
    "Теперь вы можете пользоваться ботом для мониторинга курсов USD/USD\u200bT.\n"
    "Нажмите /start чтобы открыть меню."
)

class AdminStates(StatesGroup):
    waiting_for_add_user = State()
    waiting_for_remove_user = State()
    waiting_for_ban_seller = State()
    waiting_for_unban_seller = State()
    waiting_for_bybit_session = State()


def _format_bybit_expiry(expiry: datetime) -> str:
    return expiry.astimezone(timezone(timedelta(hours=3))).strftime("%d.%m.%Y в %H:%M:%S МСК")


async def _show_admin_prompt(message: Message, state: FSMContext, text: str, next_state: State):
    if await show_screen(message.bot, message.chat.id, text, get_admin_menu_keyboard()):
        await state.set_state(next_state)


@router.message(Command("cancel"))
@router.message(F.text.casefold() == "отмена")
async def cancel_handler(message: Message, state: FSMContext) -> None:
    current_state = await state.get_state()
    if current_state is None:
        return
    if await show_screen(message.bot, message.chat.id, "Действие отменено.", get_main_menu_keyboard(is_admin=True)):
        await state.clear()


# Older Telegram messages can still have the former file button.
@router.callback_query(F.data.in_({"bybit_session_update", "bybit_session_form"}))
async def cb_bybit_session_update(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    token_preview, expires_at = current_session_info()
    current = f"Текущий токен — {token_preview}" if token_preview else "Текущий токен недоступен для сверки."
    if expires_at is None:
        expiry_text = "Срок действия не удалось определить."
    else:
        label = "Срок действия истёк" if expires_at <= datetime.now(timezone.utc) else "Действует до"
        expiry_text = f"{label} {_format_bybit_expiry(expires_at)}."
    if await show_callback_screen(
        callback,
        f"{current}\n{expiry_text}\n\nПришлите сюда значение secure-token из поля Value в Cookie-Editor. "
        "Бот сразу удалит сообщение из чата и проверит токен на Bybit.",
        get_settings_input_keyboard(),
    ):
        await state.set_state(AdminStates.waiting_for_bybit_session)


@router.message(AdminStates.waiting_for_bybit_session, ~F.text.startswith("/"))
async def process_bybit_session_update(message: Message, state: FSMContext):
    if not message.text:
        await show_screen(message.bot, message.chat.id, "Отправьте значение secure-token текстом.",
                          get_settings_input_keyboard())
        return
    try:
        deleted = await message.delete()
    except TelegramAPIError as error:
        logger.warning("source=telegram event=bybit_input_delete_failed error_kind=%s", type(error).__name__)
        deleted = False
    notice = "" if deleted else "\n\nTelegram не подтвердил удаление исходного сообщения. Удалите его из чата вручную."

    keyboard = get_settings_input_keyboard()
    try:
        count, expiry = await replace_bybit_session(message.text)
    except BybitUpdateError as error:
        response = str(error)
    except OSError as error:
        logger.warning("source=bybit_session event=update_storage_error error_kind=%s", type(error).__name__)
        response = "Не удалось записать сессию на сервере. Повторите попытку."
    else:
        await state.clear()
        deadline = _format_bybit_expiry(expiry)
        response = f"✅ Сессия Bybit обновлена. Новый токен действует до {deadline}.\nПолучено объявлений USDT/RUB: {count}."
        keyboard = get_settings_exchange_keyboard(is_admin=True)
    await show_screen(message.bot, message.chat.id, response + notice, keyboard)

@router.callback_query(F.data == "admin_menu")
async def cb_admin_menu(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id != config.admin_id:
        await callback.answer("У вас нет прав администратора.", show_alert=True)
        return

    await callback.answer()

    text = (
        "<b>👮 Управление пользователями</b>\n\n"
        "Выдать доступ:\n"
        "<code>/add_user</code>\n\n"
        "Забрать доступ:\n"
        "<code>/remove_user</code>\n\n"
        "<b>⛔ Чёрный список Bybit</b>\n\n"
        "Забанить продавца (скрыть из выдачи):\n"
        "<code>/ban_seller</code>\n\n"
        "Разбанить продавца:\n"
        "<code>/unban_seller</code>"
    )
    if await show_callback_screen(callback, text, get_admin_menu_keyboard()):
        await state.clear()

#
# 1. Добавление пользователя
#
@router.message(Command("add_user"))
async def cmd_add_user(message: Message, state: FSMContext):
    if message.from_user.id != config.admin_id:
        return

    await _show_admin_prompt(message, state, "Введите ID пользователя, которому нужно выдать доступ:",
                             AdminStates.waiting_for_add_user)

@router.message(AdminStates.waiting_for_add_user, ~F.text.startswith("/"))
async def process_add_user(message: Message, state: FSMContext, bot: Bot):
    if not (message.text or "").isdecimal():
        await show_screen(bot, message.chat.id, "❌ ID должен состоять только из цифр. Попробуйте ещё раз.",
                          get_admin_menu_keyboard())
        return

    target_id = int(message.text)
    if storage.add_user(target_id):
        result = f"✅ Пользователь {target_id} успешно добавлен в белый список."

        try:
            await bot.send_message(
                chat_id=target_id,
                text=INVITE_TEXT,
                parse_mode="HTML",
                reply_markup=get_main_menu_keyboard(is_admin=False)
            )
            result += "\n📨 Пользователь уведомлён об открытии доступа."
        except TelegramAPIError as error:
            logger.warning("source=telegram event=invite_failed error_kind=%s", type(error).__name__)
            result += ("\n⚠️ Уведомить пользователя не удалось. "
                       "Если он ещё не запускал бота, пусть отправит <b>/start</b>.")

        from ..utils.commands import set_bot_commands
        await set_bot_commands(bot)
    else:
        result = f"ℹ️ Пользователь {target_id} уже есть в белом списке."

    await state.clear()
    await show_screen(bot, message.chat.id, result, get_admin_menu_keyboard())

#
# 2. Удаление пользователя
#
@router.message(Command("remove_user"))
async def cmd_remove_user(message: Message, state: FSMContext):
    if message.from_user.id != config.admin_id:
        return

    users = storage._read_data().get("users", [])
    if not users:
        if await show_screen(message.bot, message.chat.id, "Список пользователей пуст.", get_admin_menu_keyboard()):
            await state.clear()
        return

    users_text = "\n".join([f"<code>{u}</code>" for u in users])
    await _show_admin_prompt(
        message, state,
        f"<b>Текущие пользователи:</b>\n{users_text}\n\n"
        "Введите ID пользователя для удаления (тапните по ID выше для копирования):",
        AdminStates.waiting_for_remove_user,
    )

@router.message(AdminStates.waiting_for_remove_user, ~F.text.startswith("/"))
async def process_remove_user(message: Message, state: FSMContext):
    if not (message.text or "").isdecimal():
        await show_screen(message.bot, message.chat.id, "❌ ID должен состоять только из цифр. Попробуйте ещё раз.",
                          get_admin_menu_keyboard())
        return

    target_id = int(message.text)
    if target_id == config.admin_id:
        result = "❌ Вы не можете удалить себя из белого списка."
    elif storage.remove_user(target_id):
        result = f"✅ Пользователь {target_id} удалён из белого списка."
        from ..utils.commands import set_bot_commands
        await set_bot_commands(message.bot)
    else:
        result = f"ℹ️ Пользователя {target_id} нет в белом списке."

    await state.clear()
    await show_screen(message.bot, message.chat.id, result, get_admin_menu_keyboard())


#
# 3. Баним продавца
#
@router.message(Command("ban_seller"))
async def cmd_ban_seller(message: Message, state: FSMContext):
    if message.from_user.id != config.admin_id:
        return

    await _show_admin_prompt(message, state, "Введите имя продавца Bybit для добавления в чёрный список:",
                             AdminStates.waiting_for_ban_seller)

@router.message(AdminStates.waiting_for_ban_seller, ~F.text.startswith("/"))
async def process_ban_seller(message: Message, state: FSMContext):
    seller_name = (message.text or "").strip()
    if not seller_name:
        await show_screen(message.bot, message.chat.id, "Введите имя продавца текстом.", get_admin_menu_keyboard())
        return
    seller_display = escape(seller_name)
    if banned_storage.ban_seller(seller_name):
        result = f"✅ Продавец <b>{seller_display}</b> добавлен в чёрный список."
    else:
        result = f"ℹ️ Продавец <b>{seller_display}</b> уже есть в чёрном списке."

    await state.clear()
    await show_screen(message.bot, message.chat.id, result, get_admin_menu_keyboard())


#
# 4. Разбаниваем продавца
#
@router.message(Command("unban_seller"))
async def cmd_unban_seller(message: Message, state: FSMContext):
    if message.from_user.id != config.admin_id:
        return

    banned = banned_storage.get_banned()
    if not banned:
        if await show_screen(message.bot, message.chat.id, "Чёрный список продавцов пуст.", get_admin_menu_keyboard()):
            await state.clear()
        return

    banned_text = "\n".join([f"<code>{escape(s)}</code>" for s in banned])
    await _show_admin_prompt(
        message, state,
        f"<b>Забаненные продавцы:</b>\n{banned_text}\n\n"
        "Введите имя продавца для удаления из ЧС (тапните по имени для копирования):",
        AdminStates.waiting_for_unban_seller,
    )

@router.message(AdminStates.waiting_for_unban_seller, ~F.text.startswith("/"))
async def process_unban_seller(message: Message, state: FSMContext):
    seller_name = (message.text or "").strip()
    if not seller_name:
        await show_screen(message.bot, message.chat.id, "Введите имя продавца текстом.", get_admin_menu_keyboard())
        return
    seller_display = escape(seller_name)
    if banned_storage.unban_seller(seller_name):
        result = f"✅ Продавец <b>{seller_display}</b> удалён из чёрного списка."
    else:
        result = f"ℹ️ Продавца <b>{seller_display}</b> нет в чёрном списке."

    await state.clear()
    await show_screen(message.bot, message.chat.id, result, get_admin_menu_keyboard())
