"""Render navigation and form results in a single reusable message per chat."""

import logging

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest

from ..services import publishing

logger = logging.getLogger(__name__)


async def show_screen(bot, chat_id, text, reply_markup, *, message_id=None):
    publisher = publishing.publisher
    storage = publisher.storage
    payload = dict(chat_id=chat_id, text=text, reply_markup=reply_markup, parse_mode="HTML")
    try:
        async with publisher.lock_for(chat_id):
            pinned = storage.get_all().get(str(chat_id))
            saved = storage.get_menu(chat_id)
            for target in dict.fromkeys((message_id, saved)):
                if not target or target == pinned:
                    continue
                try:
                    await bot.edit_message_text(message_id=target, **payload)
                except TelegramBadRequest as error:
                    reason = error.message.casefold()
                    if ("message to edit not found" in reason or "message can't be edited" in reason
                            or "there is no text in the message to edit" in reason):
                        continue
                    if "message is not modified" not in reason:
                        raise
                storage.set_menu(chat_id, target)
                return target

            sent = await bot.send_message(**payload)
            storage.set_menu(chat_id, sent.message_id)
            return sent.message_id
    except TelegramAPIError as error:
        logger.warning("source=telegram event=menu_update_failed error_kind=%s", type(error).__name__)
        return None


async def show_callback_screen(callback, text, reply_markup):
    return await show_screen(callback.bot, callback.message.chat.id, text, reply_markup,
                             message_id=callback.message.message_id)
