import base64
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import DeleteMessage
from aiogram.types import CallbackQuery, Message, Update
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ.setdefault("ADMIN_ID", "1")

from src.handlers import admin, user
from src.keyboards.menus import get_settings_exchange_keyboard
from src.services import bybit_session_update as update
from src.services.publishing import ReportPublisher
from src.utils.bybit_session import DEFAULT_USER_AGENT, MOBILE_USER_AGENT, default_user_agent_for_cookie, load_session
from src.utils.storage import PinnedMessageStorage


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def fixture_token(expiry, **extra_claims):
    claims = {"exp": expiry, **extra_claims}
    return f"eyJhbGciOiJIUzI1NiJ9.{b64(json.dumps(claims).encode())}.Zml4dHVyZQ"


class BybitSessionUpdateTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = directory / "bybit_session.json"
        self.enterContext(patch.object(update.config, "bybit_session_path", self.path))
        self.enterContext(patch("src.services.publishing.publisher", ReportPublisher(PinnedMessageStorage(directory / "pins.json"))))
        (directory / "bybit_update_key.pem").write_bytes(self.key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        ))
        self.now = int(time.time())
        self.previous = json.dumps({"cookie": f"secure-token={fixture_token(self.now + 600)}"}).encode()
        self.path.write_bytes(self.previous)
        self.token = fixture_token(self.now + 3600)
        self.fetch = self.enterContext(patch.object(update, "fetch_bybit_offers", new_callable=AsyncMock))

    def packet(self, token):
        header = b64(b'{"alg":"RSA-OAEP-256","enc":"A256GCM","typ":"crypto-excurs-bybit+jwe"}')
        key = AESGCM.generate_key(bit_length=256)
        nonce = os.urandom(12)
        wrapped = self.key.public_key().encrypt(
            key, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
        )
        ciphertext = AESGCM(key).encrypt(nonce, token.encode("ascii"), header.encode("ascii"))
        return ".".join([header, b64(wrapped), b64(nonce), b64(ciphertext[:-16]), b64(ciphertext[-16:])])

    async def test_updates_only_after_listing_request_succeeds(self):
        async def verify(*, candidate):
            self.assertEqual(self.path.read_bytes(), self.previous)
            self.assertEqual(candidate, (f"secure-token={self.token}", DEFAULT_USER_AGENT))
            return [object(), object()]

        self.fetch.side_effect = verify
        packet = self.packet(self.token)
        count, expiry = await update.replace_bybit_session(packet)
        self.assertEqual(count, 2)
        self.assertEqual(expiry.timestamp(), self.now + 3600)
        self.assertEqual(load_session(self.path), (f"secure-token={self.token}", DEFAULT_USER_AGENT))
        with self.assertRaises(update.BybitUpdateError):
            await update.replace_bybit_session(packet)
        self.fetch.assert_awaited_once()

    async def test_failed_bybit_request_preserves_previous_session(self):
        self.fetch.side_effect = ValueError("sensitive response content")
        with self.assertLogs(update.logger, level="WARNING") as records:
            with self.assertRaises(update.BybitUpdateError) as failure:
                await update.replace_bybit_session(self.packet(self.token))
        self.assertNotIn("sensitive response content", str(failure.exception))
        self.assertNotIn("sensitive response content", " ".join(records.output))
        self.assertEqual(self.path.read_bytes(), self.previous)

    async def test_rejects_malformed_expired_older_and_tampered_input(self):
        parts = self.packet(self.token).split(".")
        parts[3] = ("B" if parts[3].startswith("A") else "A") + parts[3][1:]
        for packet in ("invalid token", fixture_token(self.now - 1),
                       self.packet(fixture_token(self.now + 300)), ".".join(parts)):
            with self.subTest(length=len(packet)), self.assertRaises(update.BybitUpdateError):
                await update.replace_bybit_session(packet)
        self.fetch.assert_not_awaited()
        self.assertEqual(self.path.read_bytes(), self.previous)

    async def test_raw_token_and_cookie_pair_do_not_require_encryption_key(self):
        self.path.with_name("bybit_update_key.pem").unlink()
        self.fetch.return_value = [object()]
        for value in (self.token, f" secure-token={self.token}\n"):
            with self.subTest(prefixed="=" in value):
                self.path.write_bytes(self.previous)
                count, expiry = await update.replace_bybit_session(value)
                self.assertEqual(count, 1)
                self.assertEqual(expiry.timestamp(), self.now + 3600)
                self.assertEqual(load_session(self.path)[0], f"secure-token={self.token}")

    def test_update_menu_is_admin_only(self):
        for is_admin in (False, True):
            buttons = get_settings_exchange_keyboard(is_admin=is_admin).inline_keyboard
            callbacks = {button.callback_data for row in buttons for button in row}
            self.assertEqual("bybit_session_update" in callbacks, is_admin)

    def test_preview_and_expiry_come_from_secure_token_in_supported_formats(self):
        token, _ = load_session(self.path)
        token = token.removeprefix("secure-token=")
        cookie = f"first=private-value; secure-token={token}; last=private-value"
        expiry = datetime.fromtimestamp(self.now + 600, timezone.utc)
        for contents in (self.previous.decode(), f"Cookie: {cookie}", f"curl 'https://example.com' -b '{cookie}'"):
            self.path.write_text(contents, encoding="utf-8")
            self.assertEqual(update.current_session_info(), (f"{token[:8]}…{token[-8:]}", expiry))

        self.path.write_text("secure-token=small.jwt.value", encoding="utf-8")
        self.assertEqual(update.current_session_info(), (None, None))
        token = fixture_token(10**20)
        self.path.write_text(f"secure-token={token}", encoding="utf-8")
        self.assertEqual(update.current_session_info(), (f"{token[:8]}…{token[-8:]}", None))
        self.path.unlink()
        self.assertEqual(update.current_session_info(), (None, None))

    async def test_update_prompt_shows_the_expiry_of_an_expired_session(self):
        token = fixture_token(self.now - 1)
        self.path.write_text(f"secure-token={token}", encoding="utf-8")
        expiry = datetime.fromtimestamp(self.now - 1, timezone(timedelta(hours=3)))
        with patch.object(admin, "show_callback_screen", new_callable=AsyncMock) as show:
            await admin.cb_bybit_session_update(AsyncMock(), AsyncMock())
        self.assertIn(f"Срок действия истёк {expiry:%d.%m.%Y в %H:%M:%S} МСК", show.await_args.args[1])

    async def test_private_admin_callback_and_message_use_the_registered_handlers(self):
        dispatcher = Dispatcher()
        dispatcher.include_routers(user.router, admin.router)
        self.addCleanup(setattr, user.router, "_parent_router", None)
        self.addCleanup(setattr, admin.router, "_parent_router", None)
        bot = Bot("123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi")
        self.addAsyncCleanup(bot.session.close)
        self.fetch.return_value = [object()]
        admin_id = update.config.admin_id
        sender = {"id": admin_id, "is_bot": False, "first_name": "Test"}
        message = {"message_id": 10, "date": self.now, "chat": {"id": admin_id, "type": "private"}}
        callback = {"id": "test", "chat_instance": "test", "from": sender,
                    "data": "bybit_session_update", "message": message}
        with patch.object(CallbackQuery, "answer", new_callable=AsyncMock) as answer_callback, \
                patch.object(Message, "answer_document", new_callable=AsyncMock) as document, \
                patch.object(Bot, "edit_message_text", new_callable=AsyncMock) as edit, \
                patch.object(Bot, "send_message", new_callable=AsyncMock) as send, \
                patch.object(Message, "delete", new_callable=AsyncMock, return_value=True) as delete:
            denied = {**callback, "from": {**sender, "id": admin_id + 1}}
            await dispatcher.feed_update(bot, Update.model_validate({"update_id": 1, "callback_query": denied}))
            answer_callback.assert_awaited_once_with("Нет доступа.", show_alert=True)
            document.assert_not_awaited()

            await dispatcher.feed_update(bot, Update.model_validate({"update_id": 2, "callback_query": callback}))
            document.assert_not_awaited()
            prompt = edit.await_args.kwargs["text"]
            old_token = fixture_token(self.now + 600)
            self.assertIn("Пришлите сюда значение secure-token", prompt)
            self.assertIn(f"{old_token[:8]}…{old_token[-8:]}", prompt)
            self.assertNotIn(old_token, prompt)
            old_expiry = datetime.fromtimestamp(self.now + 600, timezone(timedelta(hours=3)))
            self.assertIn(f"Действует до {old_expiry:%d.%m.%Y в %H:%M:%S} МСК", prompt)
            keyboard = edit.await_args.kwargs["reply_markup"]
            self.assertEqual([[button.callback_data for button in row] for row in keyboard.inline_keyboard],
                             [["settings_menu"]])

            async def verify(*, candidate):
                delete.assert_awaited_once()
                self.assertEqual(candidate[0], f"secure-token={self.token}")
                return [object()]

            self.fetch.side_effect = verify
            submitted = {**message, "message_id": 11, "from": sender, "text": self.token}
            await dispatcher.feed_update(bot, Update.model_validate({"update_id": 3, "message": submitted}))
            response = edit.await_args.kwargs["text"]
            expiry = datetime.fromtimestamp(self.now + 3600, timezone(timedelta(hours=3)))
            self.assertIn(f"Новый токен действует до {expiry:%d.%m.%Y в %H:%M:%S} МСК", response)
            self.assertNotIn(self.token, response)

            stale_button = {**callback, "data": "bybit_session_form"}
            await dispatcher.feed_update(bot, Update.model_validate({"update_id": 4, "callback_query": stale_button}))
            self.assertIn("Пришлите сюда значение secure-token", edit.await_args.kwargs["text"])
            self.assertIn(f"Действует до {expiry:%d.%m.%Y в %H:%M:%S} МСК", edit.await_args.kwargs["text"])
            document.assert_not_awaited()
            send.assert_not_awaited()
            self.assertEqual([call.kwargs["message_id"] for call in edit.await_args_list], [10, 10, 10])
        self.assertEqual(load_session(self.path)[0], f"secure-token={self.token}")

    async def test_delete_failure_reports_manual_cleanup_and_still_checks_bybit(self):
        message = AsyncMock(text=self.token)
        message.delete.side_effect = TelegramBadRequest(
            method=DeleteMessage(chat_id=1, message_id=1), message="delete failed",
        )
        self.fetch.return_value = [object()]
        state = AsyncMock()
        with patch.object(admin, "show_screen", new_callable=AsyncMock) as show:
            await admin.process_bybit_session_update(message, state)
        response = show.await_args.args[2]
        self.assertIn("Сессия Bybit обновлена", response)
        self.assertIn("Удалите его из чата вручную", response)
        self.assertNotIn(self.token, response)
        self.fetch.assert_awaited_once()
        state.clear.assert_awaited_once()

    async def test_mobile_platform_token_uses_and_persists_mobile_user_agent(self):
        mobile_token = fixture_token(self.now + 7200, p=2)
        desktop_token = fixture_token(self.now + 7200, p=3)
        self.assertEqual(default_user_agent_for_cookie(f"secure-token={mobile_token}"), MOBILE_USER_AGENT)
        self.assertEqual(default_user_agent_for_cookie(f"secure-token={desktop_token}"), DEFAULT_USER_AGENT)

        async def verify(*, candidate):
            self.assertEqual(candidate, (f"secure-token={mobile_token}", MOBILE_USER_AGENT))
            return [object()]

        self.fetch.side_effect = verify
        count, _ = await update.replace_bybit_session(mobile_token)
        self.assertEqual(count, 1)
        self.assertEqual(load_session(self.path), (f"secure-token={mobile_token}", MOBILE_USER_AGENT))
        stored = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(stored["user_agent"], MOBILE_USER_AGENT)

        # Even if user_agent is omitted from disk, load_session infers MOBILE_USER_AGENT for p=2.
        self.path.write_text(json.dumps({"cookie": f"secure-token={mobile_token}"}), encoding="utf-8")
        self.assertEqual(load_session(self.path), (f"secure-token={mobile_token}", MOBILE_USER_AGENT))

        # Explicit user_agent in JSON still takes precedence.
        self.path.write_text(json.dumps({"cookie": f"secure-token={mobile_token}", "user_agent": "CustomUA/1.0"}), encoding="utf-8")
        self.assertEqual(load_session(self.path), (f"secure-token={mobile_token}", "CustomUA/1.0"))

    async def test_update_falls_back_to_alternate_user_agent_when_primary_rejected(self):
        seen = []

        async def verify(*, candidate):
            seen.append(candidate)
            if candidate[1] == DEFAULT_USER_AGENT:
                raise ValueError("Bybit returned no RUB listings; check the session")
            return [object(), object()]

        self.fetch.side_effect = verify
        count, _ = await update.replace_bybit_session(self.token)
        self.assertEqual(count, 2)
        self.assertEqual([ua for _, ua in seen], [DEFAULT_USER_AGENT, MOBILE_USER_AGENT])
        self.assertEqual(load_session(self.path), (f"secure-token={self.token}", MOBILE_USER_AGENT))
