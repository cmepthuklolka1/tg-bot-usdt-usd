import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import EditMessageText
from aiogram.types import CallbackQuery, Message, Update

os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ.setdefault("ADMIN_ID", "1")

from src.config import config
from src.handlers import user
from src.handlers.screens import show_screen
from src.keyboards.menus import get_main_menu_keyboard
from src.services.publishing import ReportPublisher
from src.utils.storage import PinnedMessageStorage, UserSettingsStorage


class ScreenTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.storage = PinnedMessageStorage(directory / "pins.json")
        self.storage.set_pinned(1, 21)
        self.publisher = ReportPublisher(self.storage)
        self.enterContext(patch("src.services.publishing.publisher", self.publisher))
        self.enterContext(patch.object(user, "settings_storage", UserSettingsStorage(directory / "settings.json")))
        self.bot = SimpleNamespace(edit_message_text=AsyncMock(),
                                   send_message=AsyncMock(return_value=SimpleNamespace(message_id=90)))
        self.markup = get_main_menu_keyboard()

    async def test_unchanged_and_rate_limited_edits_do_not_create_messages(self):
        self.bot.edit_message_text.side_effect = [
            TelegramBadRequest(EditMessageText(text="menu"), "message is not modified"),
            TelegramRetryAfter(EditMessageText(text="menu"), "limited", 10),
        ]
        self.assertEqual(await show_screen(self.bot, 1, "menu", self.markup, message_id=40), 40)
        self.assertIsNone(await show_screen(self.bot, 1, "menu", self.markup))
        self.assertEqual(self.storage.get_menu(1), 40)
        self.bot.send_message.assert_not_awaited()

    async def test_missing_menu_is_replaced_once_and_remembered_across_processes(self):
        self.storage.set_menu(1, 40)
        self.bot.edit_message_text.side_effect = [
            TelegramBadRequest(EditMessageText(text="menu"), "message to edit not found"), None,
        ]
        self.assertEqual(await show_screen(self.bot, 1, "menu", self.markup, message_id=21), 90)
        publisher_after_restart = ReportPublisher(PinnedMessageStorage(self.storage.path))
        with patch("src.services.publishing.publisher", publisher_after_restart):
            self.assertEqual(await show_screen(self.bot, 1, "settings", self.markup), 90)
        self.bot.send_message.assert_awaited_once()
        self.assertEqual([call.kwargs["message_id"] for call in self.bot.edit_message_text.await_args_list], [40, 90])
        self.assertEqual(self.storage.get_all(), {"1": 21})

    async def test_settings_commands_and_typed_value_use_same_screen(self):
        dispatcher = Dispatcher()
        self.enterContext(patch.object(user.router, "_parent_router", None))
        dispatcher.include_router(user.router)
        bot = Bot("123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi")
        self.addAsyncCleanup(bot.session.close)
        admin_id = config.admin_id
        sender = {"id": admin_id, "is_bot": False, "first_name": "Test"}
        base = {"date": 1700000000, "chat": {"id": admin_id, "type": "private"}}

        async def message(update_id, text):
            update = Update.model_validate({"update_id": update_id, "message": {
                **base, "message_id": update_id + 100, "from": sender, "text": text,
            }})
            await dispatcher.feed_update(bot, update)

        async def click(update_id, data):
            update = Update.model_validate({"update_id": update_id, "callback_query": {
                "id": str(update_id), "chat_instance": "test", "from": sender, "data": data,
                "message": {**base, "message_id": 90},
            }})
            await dispatcher.feed_update(bot, update)

        with (
            patch.object(Bot, "send_message", self.bot.send_message),
            patch.object(Bot, "edit_message_text", self.bot.edit_message_text),
            patch.object(CallbackQuery, "answer", new_callable=AsyncMock),
            patch.object(Message, "delete", new_callable=AsyncMock),
        ):
            await message(1, "/start")
            await message(2, "/settings")
            await click(3, "settings_bybit_1")
            await click(4, "bybit_section_amount")
            await click(5, "bybit_amount_custom")
            await message(6, "wrong")
            await message(7, "120000")
            self.assertIn("Сумма сохранена", self.bot.edit_message_text.await_args.kwargs["text"])
            await click(8, "bybit_section_display")
            await click(9, "mode_positions")
            await message(10, "1, 3")
            self.assertIn("Выдача сохранена", self.bot.edit_message_text.await_args.kwargs["text"])
            await click(11, "settings_menu")

        self.bot.send_message.assert_awaited_once()
        self.assertEqual([call.kwargs["message_id"] for call in self.bot.edit_message_text.await_args_list], [90] * 10)
