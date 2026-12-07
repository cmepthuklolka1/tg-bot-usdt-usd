"""Validate a submitted Bybit session before replacing the bot's active one."""

import asyncio
import base64
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..config import config
from ..utils.bybit_session import DEFAULT_USER_AGENT, get_secure_token, load_session, session_expires_at
from ..utils.storage import _write_json_atomic
from .bybit_p2p import fetch_bybit_offers

logger = logging.getLogger(__name__)
FORM_PATH = Path(__file__).with_name("bybit_session_update.html")
HEADER = {"alg": "RSA-OAEP-256", "enc": "A256GCM", "typ": "crypto-excurs-bybit+jwe"}
PART = re.compile(r"[A-Za-z0-9_-]+")
TOKEN = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
update_lock = asyncio.Lock()


class BybitUpdateError(Exception):
    """A session update failure with a message suitable for Telegram."""


def masked_current_token():
    try:
        cookie, _ = load_session(config.bybit_session_path)
    except (OSError, ValueError, AttributeError):
        return None
    token = get_secure_token(cookie)
    if len(token) <= 16 or not TOKEN.fullmatch(token):
        return None
    return f"{token[:8]}…{token[-8:]}"


def load_update_key():
    path = config.bybit_session_path.with_name("bybit_update_key.pem")
    try:
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    except (OSError, ValueError, TypeError):
        raise BybitUpdateError("Шифрование обновлений Bybit ещё не настроено на сервере.") from None
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
        raise BybitUpdateError("Ключ обновления Bybit на сервере имеет неподдерживаемый формат.")
    return key


def make_update_form():
    public_key = load_update_key().public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    marker = b"{{BYBIT_PUBLIC_KEY}}"
    try:
        form = FORM_PATH.read_bytes()
    except OSError:
        raise BybitUpdateError("Файл обновления Bybit сейчас недоступен.") from None
    if form.count(marker) != 1:
        raise BybitUpdateError("Файл обновления Bybit сейчас недоступен.")
    return form.replace(marker, public_key, 1)


def decrypt_update(packet, key):
    parts = packet.split(".")
    if len(packet) > 3900 or len(parts) != 5 or not all(PART.fullmatch(part) for part in parts):
        raise BybitUpdateError("Пришлите зашифрованный пакет из файла обновления Bybit.")
    try:
        header, wrapped, nonce, ciphertext, tag = (
            base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)) for part in parts
        )
        if json.loads(header) != HEADER or len(nonce) != 12 or len(tag) != 16:
            raise ValueError("Invalid envelope")
        content_key = key.decrypt(
            wrapped, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
        )
        if len(content_key) != 32:
            raise ValueError("Invalid key size")
        token = AESGCM(content_key).decrypt(nonce, ciphertext + tag, parts[0].encode("ascii")).decode("ascii")
        if not TOKEN.fullmatch(token):
            raise ValueError("Invalid session format")
    except (ValueError, InvalidTag):
        raise BybitUpdateError("Пакет не прочитан. Откройте свежий файл обновления из настроек и зашифруйте токен заново.") from None
    return f"secure-token={token}"


async def replace_bybit_session(value):
    value = value.strip()
    token = value.removeprefix("secure-token=")
    if TOKEN.fullmatch(token):
        cookie = f"secure-token={token}"
    elif value.count(".") == 4:
        cookie = decrypt_update(value, load_update_key())
    else:
        raise BybitUpdateError("Скопируйте целиком значение secure-token из поля Value в Cookie-Editor.")
    expires = session_expires_at(cookie)
    try:
        expiry_date = datetime.fromtimestamp(expires, timezone.utc) if expires is not None else None
    except (OverflowError, OSError, ValueError):
        expiry_date = None
    if expiry_date is None or expires <= time.time():
        raise BybitUpdateError("Срок нового токена уже истёк или не читается. Возьмите свежую сессию из Bybit.")

    path = config.bybit_session_path
    async with update_lock:
        previous = path.read_bytes() if path.exists() else None
        try:
            previous_expiry = session_expires_at(load_session(path)[0])
        except (FileNotFoundError, ValueError, AttributeError):
            previous_expiry = None
        if previous_expiry is not None and expires <= previous_expiry:
            raise BybitUpdateError("Этот токен уже установлен или истекает раньше текущего. Используйте более свежую сессию.")
        try:
            offers = await fetch_bybit_offers(candidate=(cookie, DEFAULT_USER_AGENT))
        except Exception as error:
            logger.warning("source=bybit_session event=update_rejected error_kind=%s", type(error).__name__)
            raise BybitUpdateError("Bybit не вернул объявления с новой сессией. Продолжаем использовать текущую.") from None
        if expires <= time.time():
            raise BybitUpdateError("Новая сессия истекла во время проверки. Возьмите свежий токен.")
        if previous != (path.read_bytes() if path.exists() else None):
            raise BybitUpdateError("Файл сессии обновился во время проверки. Повторите операцию с самым свежим токеном.")
        _write_json_atomic(path, {"cookie": cookie})

    return len(offers), expiry_date
