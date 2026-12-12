import logging
from functools import partial

from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession

from ..config import config
from ..domain.models import BybitP2PResponse, P2PItem
from ..utils.bybit_session import load_session, session_is_expired
from ..utils.http import HTTPFailure, check_response, get_session, request_timeout
from ..utils.retry import DEFAULT_RETRY
from ..utils.storage import BannedSellersStorage

logger = logging.getLogger(__name__)

URL = "https://www.bybit.com/x-api/fiat/otc/item/online"
direct_session = partial(
    AsyncSession, trust_env=False, discard_cookies=True, curl_options={CurlOpt.NOPROXY: "*"},
)

HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Origin": "https://www.bybit.com",
    "Referer": "https://www.bybit.com/ru-RU/p2p/buy/USDT/RUB",
}

# Payment method IDs for RUB market on Bybit P2P:
# "14" = Cash Deposit to Bank
# "18" = Mobile Top-Up / Phone Top-Up
# "40" = Bank Transfer (SBP / Sberbank / T-Bank etc.)
WANTED_PAYMENT_IDS = {"14", "18", "40"}

# API filter: pass wanted IDs so server pre-filters results server-side.
# The server returns a seller if ANY of their methods matches.
# We then apply a client-side whitelist to keep only sellers who have
# at least one of our wanted methods.
PAYMENT_IDS = sorted(WANTED_PAYMENT_IDS)

banned_storage = BannedSellersStorage()

# side=1 means "Buy USDT" (user sells RUB, buys USDT)
PAYLOAD = {
    "userId": "",
    "tokenId": "USDT",
    "currencyId": "RUB",
    "payment": PAYMENT_IDS,
    "side": "1",
    "size": "100",  # Fetch large batch to have enough after filtering
    "page": "1",
    "amount": "",
    "authMaker": False,
    "canTrade": True,  # Only ads eligible for the authenticated account.
}


@DEFAULT_RETRY
async def fetch_bybit_offers(*, candidate: tuple[str, str] | None = None) -> list[P2PItem]:
    """Fetch USDT/RUB listings with the operator's current Bybit session."""
    try:
        cookie, user_agent = candidate if candidate is not None else load_session(config.bybit_session_path)
    except (OSError, ValueError, AttributeError):
        logger.warning("source=bybit error_kind=session_config_error")
        raise ValueError("Bybit session is missing or invalid") from None
    if session_is_expired(cookie):
        logger.warning("source=bybit error_kind=session_expired")
        raise HTTPFailure(401)

    headers = {**HEADERS, "Cookie": cookie, "User-Agent": user_agent}
    session = get_session("bybit", factory=direct_session)
    response = await session.post(
        URL, headers=headers, json=PAYLOAD, timeout=request_timeout(), allow_redirects=False,
    )
    check_response(response)
    if response.status_code != 200:
        raise HTTPFailure(response.status_code)

    data = response.json()
    if not isinstance(data, dict) or data.get("ret_code") != 0:
        raise ValueError("Bybit returned a non-success status")
    result = BybitP2PResponse.model_validate(data).result
    if not result.items:
        # Bybit also returns HTTP 200 and an empty list when the session is rejected.
        raise ValueError("Bybit returned no RUB listings; check the session")
    return result.items


def filter_bybit_offers(items: list[P2PItem], amount: float, banned=None) -> list[P2PItem]:
    """Amount is the user's actual order size in RUB, not a seller-limit threshold."""
    banned_lower = {name.lower() for name in (banned_storage.get_banned() if banned is None else banned)}
    return [item for item in items
            if item.minAmount <= amount <= item.maxAmount
            and item.lastQuantity * item.price >= amount
            and set(item.payments) & WANTED_PAYMENT_IDS
            and item.nickName.lower() not in banned_lower]


async def fetch_bybit_p2p_rates(min_amount: float = 100_000.0) -> list[P2PItem]:
    return filter_bybit_offers(await fetch_bybit_offers(), min_amount)
