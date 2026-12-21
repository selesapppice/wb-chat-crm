"""Local CRM identities and browser sessions; no WB credentials are handled here."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import re
import secrets
import threading
import time

from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import User, UserSession


AUTH_COOKIE = "wb_crm_session"
SESSION_HOURS = 12
ROLES = frozenset({"employee", "manager", "developer"})
_ATTEMPTS: dict[str, list[float]] = {}
_ATTEMPT_LOCK = threading.Lock()
_LOGIN_WINDOW_SECONDS = 15 * 60
_LOGIN_MAX_FAILURES = 8
OWNER_REQUIRED = "Это действие доступно только владельцу CRM"
OWNER_FACTOR_REQUIRED = "owner_second_factor_required"


@dataclass(frozen=True)
class Principal:
    id: int
    login: str
    display_name: str
    role: str
    visible_accounts_json: str | None = None
    permissions: frozenset = frozenset()
    is_owner: bool = False
    owner_factor: bool = False
    access_source: str = "preset"

    def can(self, permission: str) -> bool:
        return permission in self.permissions

    def public(self) -> dict:
        return {"id": self.id, "login": self.login, "display_name": self.display_name, "role": self.role,
                "permissions": sorted(self.permissions), "is_owner": self.is_owner,
                "owner_factor": self.owner_factor, "access_source": self.access_source}


def can(principal: Principal | None, permission: str) -> bool:
    return principal is not None and permission in principal.permissions


def owner_admin(principal: Principal | None) -> bool:
    return bool(principal is not None and principal.is_owner and principal.owner_factor)


def require_permission(request: Request, *permissions: str) -> Principal:
    """At least one of the permissions; the owner holds every work permission."""
    principal = getattr(request.state, "auth_user", None)
    if principal is None or not any(item in principal.permissions for item in permissions):
        raise HTTPException(403, "Нет права на это действие. Обратитесь к владельцу CRM")
    return principal


def require_owner(request: Request) -> Principal:
    principal = getattr(request.state, "auth_user", None)
    if principal is None or not principal.is_owner:
        raise HTTPException(403, OWNER_REQUIRED)
    return principal


def require_owner_admin(request: Request) -> Principal:
    """Administration needs the owner signed in with a configured second step."""
    principal = require_owner(request)
    if not principal.owner_factor:
        raise HTTPException(403, OWNER_FACTOR_REQUIRED)
    return principal


def require_operations_access(request: Request) -> Principal:
    principal = getattr(request.state, "auth_user", None)
    if principal is None or "operations" not in principal.permissions:
        raise HTTPException(403, "Технический пульт доступен по праву «Технический пульт»")
    return principal


def normalize_login(value: str) -> str:
    login = value.strip().casefold()
    if not re.fullmatch(r"[\w][\w.-]{2,47}", login, flags=re.UNICODE):
        raise ValueError("Логин: от 3 до 48 букв или цифр; также допустимы . _ -")
    return login


def hash_password(password: str) -> tuple[str, str]:
    if not 12 <= len(password) <= 200:
        raise ValueError("Пароль должен содержать от 12 до 200 символов")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return salt.hex(), digest.hex()


def verify_password(password: str, salt_hex: str, digest_hex: str) -> bool:
    try:
        digest = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt_hex),
                                n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(digest, bytes.fromhex(digest_hex))
    except (ValueError, OverflowError):
        return False


def users_exist(db: Session) -> bool:
    return db.scalar(select(User.id).limit(1)) is not None


def issue_session(db: Session, user: User) -> str:
    token = secrets.token_urlsafe(32)
    db.add(UserSession(
        user_id=user.id,
        token_hash=hashlib.sha256(token.encode("ascii")).hexdigest(),
        expires_at=datetime.now(timezone.utc) + timedelta(hours=SESSION_HOURS),
    ))
    return token


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def principal_for_token(db: Session, token: str | None) -> Principal | None:
    if not token or len(token) > 200:
        return None
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    row = db.execute(select(UserSession, User).join(User, User.id == UserSession.user_id).where(
        UserSession.token_hash == token_hash,
    )).first()
    if row is None:
        return None
    session, user = row
    if session.revoked_at or not user.active or user.role not in ROLES:
        return None
    if _utc(session.expires_at) <= datetime.now(timezone.utc):
        return None
    from .access_control import resolve
    is_owner, permissions, source, factor = resolve(db, user)
    return Principal(id=user.id, login=user.login, display_name=user.display_name, role=user.role,
                     visible_accounts_json=user.visible_accounts_json, permissions=permissions,
                     is_owner=is_owner, owner_factor=factor, access_source=source)


def revoke_token(db: Session, token: str | None) -> None:
    if not token or len(token) > 200:
        return
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    row = db.scalar(select(UserSession).where(UserSession.token_hash == token_hash))
    if row is not None and row.revoked_at is None:
        row.revoked_at = datetime.now(timezone.utc)


def login_allowed(client_key: str) -> bool:
    now = time.monotonic()
    with _ATTEMPT_LOCK:
        recent = [item for item in _ATTEMPTS.get(client_key, []) if now - item < _LOGIN_WINDOW_SECONDS]
        if recent:
            _ATTEMPTS[client_key] = recent
        else:
            _ATTEMPTS.pop(client_key, None)
        return len(recent) < _LOGIN_MAX_FAILURES


def record_login_failure(client_key: str) -> None:
    with _ATTEMPT_LOCK:
        _ATTEMPTS.setdefault(client_key, []).append(time.monotonic())


def clear_login_failures(client_key: str) -> None:
    with _ATTEMPT_LOCK:
        _ATTEMPTS.pop(client_key, None)
