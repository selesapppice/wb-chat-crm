"""Optional authenticator codes for local CRM users. No remote enrollment service."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from datetime import datetime, timezone

from fastapi import HTTPException, Request
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from .models import User, UserAccessEvent, UserSession
from .secret_store import _dpapi, TokenStoreError
from .user_auth import (
    AUTH_COOKIE, clear_login_failures, login_allowed, principal_for_token,
    record_login_failure, verify_password,
)

SETUP_TTL = 600
ISSUER = "WB CRM"
UNAVAILABLE = "Не удалось открыть ключ входа. Используйте резервный код или восстановите исходный ключ защиты."


def now_seconds() -> int:
    return int(time.time())


def protect(user_id: int, secret: bytes) -> bytes:
    return _dpapi(secret, f"auth-totp-v1:{user_id}", protect=True)


def unprotect(user_id: int, ciphertext: bytes) -> bytes:
    return _dpapi(ciphertext, f"auth-totp-v1:{user_id}", protect=False)


def _read(user: User) -> dict:
    if user.two_factor_json is None:
        return {}
    try:
        data = json.loads(user.two_factor_json)
        if (not isinstance(data, dict) or data.get("state") not in ("pending", "active")
                or not isinstance(data.get("encrypted"), str) or not data["encrypted"] or data.get("version") != 1):
            raise ValueError()
        if data["state"] == "active" and (
                not isinstance(data.get("last"), int) or not isinstance(data.get("backup"), list)
                or any(not isinstance(h, str) or not re.fullmatch(r"[a-f0-9]{64}", h) for h in data["backup"])):
            raise ValueError()
        return data
    except (TypeError, ValueError):
        # A damaged credential must never downgrade to password-only authentication.
        raise HTTPException(503, "Не удалось проверить настройки входа") from None


def _save(user: User, data: dict) -> None:
    user.two_factor_json = json.dumps(data, separators=(",", ":")) if data else None


def discard_pending(user: User) -> None:
    if _read(user).get("state") == "pending":
        _save(user, {})


def _event(db: Session, user: User, action: str) -> None:
    db.add(UserAccessEvent(actor_user_id=user.id, subject_user_id=user.id, action=action))


def _totp(key: bytes, counter: int) -> str:
    # RFC 6238, 30-second steps, SHA-1, six decimal digits.
    digest = hmac.digest(key, counter.to_bytes(8, "big"), "sha1")
    offset = digest[-1] & 15
    value = int.from_bytes(digest[offset:offset + 4], "big") & 0x7fffffff
    return f"{value % 1_000_000:06d}"


def _backup_hash(user_id: int, code: str) -> str:
    return hashlib.sha256(f"recovery-v1:{user_id}:{code}".encode("ascii")).hexdigest()


def _check_limit(user: User) -> str:
    key = f"second-factor:{user.id}"
    if not login_allowed(key):
        raise HTTPException(429, "Слишком много попыток. Попробуйте через 15 минут")
    return key


def _consume(db: Session, user: User, data: dict, code: str) -> None:
    key = _check_limit(user)
    code = code.strip()
    if re.fullmatch(r"[0-9]{6}", code):
        try:
            secret = unprotect(user.id, bytes.fromhex(data["encrypted"]))
        except (ValueError, TypeError, TokenStoreError, OSError):
            raise HTTPException(503, UNAVAILABLE) from None
        step = now_seconds() // 30
        for counter in (step, step - 1, step + 1):
            if counter >= 0 and counter > data.get("last", -1) and hmac.compare_digest(_totp(secret, counter), code):
                data["last"] = counter
                clear_login_failures(key)
                return
    elif data["state"] == "active":
        compact = code.replace("-", "").replace(" ", "").upper()
        if re.fullmatch(r"[A-F0-9]{20}", compact):
            digest = _backup_hash(user.id, compact)
            for index, saved in enumerate(data["backup"]):
                if hmac.compare_digest(digest, saved):
                    data["backup"].pop(index)
                    _event(db, user, "recovery_code_used")
                    clear_login_failures(key)
                    return
    record_login_failure(key)
    raise HTTPException(401, "invalid_second_factor")


def lock_write(db: Session) -> None:
    # Serialize login, enrollment, recovery and administrative changes. Commit
    # consumption and session issuance together, even for simultaneous requests.
    if db.get_bind().dialect.name == "sqlite":
        db.execute(text("BEGIN IMMEDIATE"))


def verify_login(db: Session, user: User, code: str | None) -> None:
    data = _read(user)
    if data.get("state") != "active":
        return
    if not code:
        raise HTTPException(401, "second_factor_required")
    _consume(db, user, data, code)
    _save(user, data)


def manage(db: Session, request: Request, action: str, password: str = "", code: str = "") -> dict:
    if action != "status":
        lock_write(db)
    token = request.cookies.get(AUTH_COOKIE)
    actor = principal_for_token(db, token)
    if not actor or actor.id != getattr(getattr(request.state, "auth_user", None), "id", None):
        raise HTTPException(401, "login_required")
    user = db.scalar(select(User).where(User.id == actor.id).with_for_update())
    data = _read(user)
    enabled = data.get("state") == "active"
    if action == "status":
        return {"enabled": enabled, "recovery_remaining": len(data["backup"]) if enabled else 0}
    key = _check_limit(user)
    if not verify_password(password, user.password_salt, user.password_hash):
        record_login_failure(key)
        raise HTTPException(401, "Неверный пароль")
    owner = hashlib.sha256(token.encode("utf-8")).hexdigest()
    if action == "start":
        if enabled:
            raise HTTPException(409, "Вход по коду уже включён")
        secret = secrets.token_bytes(20)
        try:
            encrypted = protect(user.id, secret).hex()
        except (TokenStoreError, OSError):
            raise HTTPException(503, "Не удалось защитить ключ входа. Проверьте хранилище ключей сервера или Windows.") from None
        _save(user, dict(version=1, state="pending", encrypted=encrypted,
                         owner=owner, expires=now_seconds() + SETUP_TTL))
        db.commit()
        return {"secret": base64.b32encode(secret).decode("ascii"), "issuer": ISSUER,
                "login": user.login, "expires_in": SETUP_TTL}
    if action == "confirm":
        if (data.get("state") != "pending" or data.get("owner") != owner
                or data.get("expires", 0) <= now_seconds()):
            raise HTTPException(409, "Начните подключение заново в этом окне")
        _consume(db, user, data, code)
        codes = [secrets.token_hex(10).upper() for _ in range(8)]
        _save(user, dict(version=1, state="active", encrypted=data["encrypted"], last=data["last"],
                         backup=[_backup_hash(user.id, c) for c in codes]))
        result = {"enabled": True, "recovery_codes": ["-".join(c[i:i+5] for i in range(0, 20, 5)) for c in codes]}
        _event(db, user, "two_factor_enabled")
    elif action == "disable":
        if not enabled:
            raise HTTPException(409, "Вход по коду уже выключен")
        _consume(db, user, data, code)
        _save(user, {})
        result = {"enabled": False}
        _event(db, user, "two_factor_disabled")
    else:
        raise HTTPException(404)
    now = datetime.now(timezone.utc)
    user.updated_at = now
    db.execute(update(UserSession).where(
        UserSession.user_id == user.id, UserSession.revoked_at.is_(None), UserSession.token_hash != owner
    ).values(revoked_at=now))
    db.commit()
    return result
