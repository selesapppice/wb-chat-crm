"""Owner-only endpoints: claiming ownership and the owner's Telegram second step.

These routes are on the CRM's own page (localhost or the configured HTTPS
origin), never under /api/local-settings. Request bodies with a bot token are
never echoed: validation errors for /api/owner/* are replaced by a fixed text.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool
from sqlalchemy import update
from sqlalchemy.orm import Session

from . import owner_access, owner_telegram, two_factor
from .access_control import owner_user_id
from .config import get_settings
from .database import SessionLocal
from .local_backup import sqlite_database_path
from .models import CrmOwner, OwnerTelegramFactor, User, UserAccessEvent, UserSession
from .request_guard import require_own_page
from .user_auth import (
    AUTH_COOKIE, clear_login_failures, login_allowed, principal_for_token, record_login_failure,
    require_owner, verify_password,
)

router = APIRouter()


def get_owner_db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


DbSession = Annotated[Session, Depends(get_owner_db)]


def database_path():
    return sqlite_database_path(get_settings().database_url)


class ClaimBody(BaseModel):
    claim_code: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=200)


class PasswordBody(BaseModel):
    password: str = Field(min_length=1, max_length=200)


class FactorBody(PasswordBody):
    code: str = Field(min_length=1, max_length=64)
    challenge_id: str | None = Field(default=None, max_length=48)


class BindBody(PasswordBody):
    bot_token: str = Field(min_length=1, max_length=120)
    chat_id: str = Field(min_length=1, max_length=24)
    recipient: Literal["private", "channel"] = "private"
    channel_ack: StrictBool = False
    code: str | None = Field(default=None, max_length=64)
    challenge_id: str | None = Field(default=None, max_length=48)


class ConfirmBody(BaseModel):
    challenge_id: str = Field(min_length=1, max_length=48)
    code: str = Field(min_length=1, max_length=16)


def _session_hash(request: Request) -> str:
    return hashlib.sha256((request.cookies.get(AUTH_COOKIE) or "").encode("utf-8")).hexdigest()


def _signed_in_user(request: Request, db: Session, *, owner: bool) -> User:
    """Re-read the session inside the write lock: a change elsewhere wins."""
    expected = getattr(request.state, "auth_user", None)
    actor = principal_for_token(db, request.cookies.get(AUTH_COOKIE))
    if actor is None or expected is None or actor.id != expected.id:
        raise HTTPException(401, "login_required")
    if owner and not actor.is_owner:
        raise HTTPException(403, "Это действие доступно только владельцу CRM")
    return db.get(User, actor.id)


def _check_password(user: User, password: str) -> None:
    key = two_factor._check_limit(user)
    if not verify_password(password, user.password_salt, user.password_hash):
        record_login_failure(key)
        raise HTTPException(401, "Неверный пароль")


def _revoke_other_sessions(db: Session, user_id: int, keep_hash: str | None) -> None:
    query = update(UserSession).where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
    if keep_hash:
        query = query.where(UserSession.token_hash != keep_hash)
    db.execute(query.values(revoked_at=datetime.now(timezone.utc)))


def _send(db: Session, issued: owner_telegram.Issued) -> dict:
    db.commit()  # Never hold the SQLite write lock during the network call.
    result = owner_telegram.deliver(issued)
    two_factor.lock_write(db)
    owner_telegram.record_delivery(db, issued, result)
    db.commit()
    return owner_telegram.delivery_view(issued, result)


def _status(db: Session, request: Request) -> dict:
    principal = getattr(request.state, "auth_user", None)
    owner_id = owner_user_id(db)
    result = {"owner_assigned": owner_id is not None, "is_owner": bool(principal and principal.is_owner),
              "claim_available": owner_id is None, "owner_factor": bool(principal and principal.owner_factor)}
    if principal and principal.is_owner:
        result["telegram"] = owner_telegram.status_view(db, db.get(User, principal.id), True)
    return result


@router.get("/api/owner/status")
def owner_status(request: Request, db: DbSession):
    require_own_page(request)
    return _status(db, request)


@router.post("/api/owner/claim")
def claim_owner(body: ClaimBody, request: Request, db: DbSession):
    require_own_page(request)
    client_key = "owner-claim:" + (request.client.host if request.client else "unknown")
    if not login_allowed(client_key):
        raise HTTPException(429, "Слишком много попыток. Попробуйте через 15 минут")
    two_factor.lock_write(db)
    user = _signed_in_user(request, db, owner=False)
    mode = owner_access.read_claim(database_path(), body.claim_code)
    if not verify_password(body.password, user.password_salt, user.password_hash) or mode is None:
        record_login_failure(client_key)
        raise HTTPException(401, "Неверный пароль или код назначения")
    current = db.get(CrmOwner, 1)
    if current is not None and mode != "transfer":
        raise HTTPException(409, "Владелец уже назначен. Для передачи нужен код передачи с сервера")
    if current is not None and current.user_id == user.id:
        raise HTTPException(409, "Вы уже владелец CRM")
    clear_login_failures(client_key)
    now = datetime.now(timezone.utc)
    if current is None:
        db.add(CrmOwner(singleton=1, user_id=user.id, claimed_via="claim", claimed_at=now))
        db.add(UserAccessEvent(actor_user_id=user.id, subject_user_id=user.id, action="owner_claim"))
    else:
        previous = current.user_id
        current.user_id, current.claimed_via, current.claimed_at = user.id, "transfer", now
        # The previous owner keeps their work preset, but not the owner's sign-in channel or sessions.
        factor = db.get(OwnerTelegramFactor, previous)
        if factor is not None:
            db.delete(factor)
        owner_telegram.supersede(db, previous)
        _revoke_other_sessions(db, previous, None)
        db.add(UserAccessEvent(actor_user_id=user.id, subject_user_id=previous, action="owner_transfer_out"))
        db.add(UserAccessEvent(actor_user_id=user.id, subject_user_id=user.id, action="owner_transfer_in"))
    db.commit()
    owner_access.discard_claim(database_path())
    request.state.auth_user = principal_for_token(db, request.cookies.get(AUTH_COOKIE))
    return _status(db, request)


@router.get("/api/owner/telegram")
def telegram_status(request: Request, db: DbSession):
    require_own_page(request)
    principal = require_owner(request)
    return owner_telegram.status_view(db, db.get(User, principal.id), True)


@router.post("/api/owner/telegram/reauth")
def telegram_reauth(body: PasswordBody, request: Request, db: DbSession):
    """Send a code to the current recipient to confirm a change of the second step."""
    require_own_page(request)
    require_owner(request)
    two_factor.lock_write(db)
    user = _signed_in_user(request, db, owner=True)
    _check_password(user, body.password)
    if owner_telegram.factor(db, user.id) is None:
        raise HTTPException(409, "Telegram для входа не подключён")
    session = _session_hash(request)
    reuse = owner_telegram.open_challenge_view(db, user.id, "reauth", session)
    if reuse:
        db.commit()
        return {"challenge": reuse}
    return {"challenge": _send(db, owner_telegram.issue(db, user, "reauth", session_hash=session))}


@router.post("/api/owner/telegram/bind")
def telegram_bind(body: BindBody, request: Request, db: DbSession):
    require_own_page(request)
    require_owner(request)
    two_factor.lock_write(db)
    user = _signed_in_user(request, db, owner=True)
    _check_password(user, body.password)
    token, chat_id = body.bot_token.strip(), body.chat_id.strip()
    owner_telegram.check_recipient(token, chat_id, body.recipient, body.channel_ack)
    session = _session_hash(request)
    totp = two_factor._read(user).get("state") == "active"
    if totp or owner_telegram.factor(db, user.id) is not None:
        # Replacing a configured second step needs that step (or a recovery code), not the password alone.
        if not body.code:
            raise HTTPException(401, "current_factor_required")
        owner_telegram.verify_second_step(db, user, body.code, body.challenge_id, "reauth",
                                          owner=True, session_hash=session)
    issued = owner_telegram.issue(db, user, "bind", session_hash=session, chat_id=chat_id, token=token)
    view = _send(db, issued)
    if view["delivery"] == "failed":
        return JSONResponse({"detail": view.get("message") or "Telegram не принял сообщение", "challenge": view},
                            status_code=502)
    return {"challenge": view, "warning": owner_telegram.CHANNEL_WARNING if body.recipient == "channel"
            else owner_telegram.WARNING}


@router.post("/api/owner/telegram/confirm")
def telegram_confirm(body: ConfirmBody, request: Request, db: DbSession):
    require_own_page(request)
    require_owner(request)
    two_factor.lock_write(db)
    user = _signed_in_user(request, db, owner=True)
    session = _session_hash(request)
    challenge = owner_telegram.consume(db, user, body.challenge_id, body.code.replace(" ", "").strip(), "bind", session)
    codes = owner_telegram.activate(db, user, challenge)
    owner_telegram.supersede(db, user.id, ("login", "reauth"))
    _revoke_other_sessions(db, user.id, session)
    user.updated_at = datetime.now(timezone.utc)
    db.commit()
    request.state.auth_user = principal_for_token(db, request.cookies.get(AUTH_COOKIE))
    return {**owner_telegram.status_view(db, user, True), "recovery_codes": codes}


@router.post("/api/owner/telegram/disable")
def telegram_disable(body: FactorBody, request: Request, db: DbSession):
    require_own_page(request)
    require_owner(request)
    two_factor.lock_write(db)
    user = _signed_in_user(request, db, owner=True)
    _check_password(user, body.password)
    row = owner_telegram.factor(db, user.id)
    if row is None:
        raise HTTPException(409, "Telegram для входа не подключён")
    session = _session_hash(request)
    owner_telegram.verify_second_step(db, user, body.code, body.challenge_id, "reauth", owner=True, session_hash=session)
    db.delete(row)
    owner_telegram.supersede(db, user.id)
    _revoke_other_sessions(db, user.id, session)
    db.add(UserAccessEvent(actor_user_id=user.id, subject_user_id=user.id, action="telegram_disabled"))
    db.commit()
    return owner_telegram.status_view(db, user, True)


@router.post("/api/owner/telegram/recovery")
def telegram_recovery_codes(body: FactorBody, request: Request, db: DbSession):
    require_own_page(request)
    require_owner(request)
    two_factor.lock_write(db)
    user = _signed_in_user(request, db, owner=True)
    _check_password(user, body.password)
    row = owner_telegram.factor(db, user.id)
    if row is None:
        raise HTTPException(409, "Telegram для входа не подключён")
    session = _session_hash(request)
    owner_telegram.verify_second_step(db, user, body.code, body.challenge_id, "reauth", owner=True, session_hash=session)
    codes, hashes = owner_telegram.new_recovery_codes(user.id)
    row.recovery_json = json.dumps(hashes)
    db.add(UserAccessEvent(actor_user_id=user.id, subject_user_id=user.id, action="telegram_recovery_codes"))
    db.commit()
    return {**owner_telegram.status_view(db, user, True), "recovery_codes": codes}
