from __future__ import annotations

import hashlib
import hmac
import secrets
import time


COOKIE_NAME = "wbcrm_developer"
_SALT = b"wb-chat-crm-developer-session-v1"


def _signing_key(password: str) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), _SALT, 120_000)


def create_developer_token(password: str, hours: int = 8, now: int | None = None) -> str:
    if not password:
        raise ValueError("Пароль разработчика не настроен")
    issued_at = int(time.time()) if now is None else int(now)
    expires_at = issued_at + max(1, hours) * 3600
    nonce = secrets.token_urlsafe(12)
    payload = f"{expires_at}.{nonce}"
    signature = hmac.new(_signing_key(password), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def verify_developer_token(token: str | None, password: str, now: int | None = None) -> bool:
    if not token or not password:
        return False
    try:
        expires_raw, nonce, signature = token.split(".", 2)
        expires_at = int(expires_raw)
    except (TypeError, ValueError):
        return False
    current_time = int(time.time()) if now is None else int(now)
    if expires_at <= current_time or not nonce:
        return False
    payload = f"{expires_at}.{nonce}"
    expected = hmac.new(_signing_key(password), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, expected)

