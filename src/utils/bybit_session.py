"""Read a local Bybit browser session without exposing its contents."""

import base64
import json
import shlex
import time


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
MOBILE_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"
)


def _token_claims(cookie):
    parts = get_secure_token(cookie).split(".")
    if len(parts) != 3:
        return None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except ValueError:
        return None
    return claims if isinstance(claims, dict) else None


def default_user_agent_for_cookie(cookie):
    """Match Bybit's JWT platform claim (p=2 is mobile web, p=3 is desktop web)."""
    claims = _token_claims(cookie)
    if claims and claims.get("p") == 2:
        return MOBILE_USER_AGENT
    return DEFAULT_USER_AGENT


def load_session(path):
    cookie = path.read_text(encoding="utf-8-sig").strip()
    user_agent = None
    has_explicit_ua = False
    if cookie.startswith("{"):
        data = json.loads(cookie)
        cookie = data.get("cookie", "")
        if "user_agent" in data:
            user_agent = data["user_agent"]
            has_explicit_ua = True
    elif cookie and cookie.split(maxsplit=1)[0] in {"curl", "curl.exe"}:
        # Parse a DevTools Copy as cURL (bash) export as data.
        args = iter(shlex.split(cookie.replace("\\\n", " "))[1:])
        cookie = ""
        for option in args:
            if option in ("-b", "--cookie"):
                cookie = next(args, "")
            elif option in ("-H", "--header"):
                name, _, value = next(args, "").partition(":")
                if name.lower() == "cookie":
                    cookie = value
                elif name.lower() == "user-agent":
                    user_agent = value
                    has_explicit_ua = True
    elif cookie.lower().startswith("cookie:"):
        cookie = cookie[7:]

    if not has_explicit_ua:
        user_agent = default_user_agent_for_cookie(cookie)

    for value in (cookie, user_agent):
        if not isinstance(value, str) or not value.strip() or not value.isascii() or not value.isprintable():
            raise ValueError("Invalid Bybit session header")
    if "..." in cookie or "=" not in cookie:
        raise ValueError("Incomplete Bybit session cookie")
    return cookie.strip(), user_agent.strip()


def get_secure_token(cookie):
    for pair in cookie.split(";"):
        name, _, token = pair.strip().partition("=")
        if name == "secure-token":
            return token
    return ""


def session_expires_at(cookie):
    claims = _token_claims(cookie)
    expiry = claims.get("exp") if claims else None
    return expiry if type(expiry) in (int, float) and 0 <= expiry < float("inf") else None


def session_is_expired(cookie):
    # A future expiry does not establish that Bybit still accepts the session.
    expiry = session_expires_at(cookie)
    return expiry is not None and expiry <= time.time()
