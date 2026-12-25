"""EcomOS authorization code flow. The verifier never leaves the backend."""
import asyncio
import base64
import hashlib
import hmac
import re
import secrets
from datetime import timedelta
from urllib.parse import parse_qsl, urlencode

import httpx
from fastapi import Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from .access_control import PRESETS, dump_profile, landing, resolve
from .models import (EcomosAttempt, EcomosBinding, EcomosSession, User, UserAccessEvent,
                     UserAccessProfile, utcnow)
from .two_factor import lock_write
from .user_auth import AUTH_COOKIE, ROLES, SESSION_HOURS, hash_password, issue_session, revoke_token, users_exist

CRM_HOST = "crm.ecom-group.ru"
ECOMOS = "https://ecom-group.ru"
PROVIDER = ECOMOS + "/api/v1/accounts/crm/"
START = "/sso/ecomos/start"
CALLBACK = "/sso/ecomos/callback"
FLOW_COOKIE = "__Host-crm-ecomos"
FLOW_SECONDS = 300
MAX_FORM = 8192


def crm_host(request: Request) -> bool:
    return request.url.scheme == "https" and request.headers.getlist("host") in (
        [CRM_HOST], [CRM_HOST + ":443"])


def _digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _browser(request):
    value = request.cookies.get(FLOW_COOKIE, "")
    return _digest(value) if re.fullmatch(r"[a-zA-Z0-9_-]{43}", value) else None


def _error(status, message):
    response = PlainTextResponse(message, status_code=status)
    response.delete_cookie(FLOW_COOKIE, path="/", secure=True, httponly=True, samesite="strict")
    response.delete_cookie(AUTH_COOKIE, path="/", secure=True, httponly=True, samesite="strict")
    return response


def start(request, sessions):
    teams = request.query_params.getlist("team_id")
    valid = len(teams) == 1 and re.fullmatch("[1-9][0-9]{0,18}", teams[0]) and int(teams[0]) < 2**63
    with sessions() as db:
        lock_write(db)
        revoke_token(db, request.cookies.get(AUTH_COOKIE))
        db.execute(delete(EcomosAttempt).where(
            (EcomosAttempt.expires_at <= utcnow()) | (EcomosAttempt.browser_hash == _browser(request))))
        if not valid:
            db.commit()
            return _error(400, "Для входа нужен корректный ID команды EcomOS.")
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(32)
        browser = secrets.token_urlsafe(32)
        db.add(EcomosAttempt(browser_hash=_digest(browser), state=state, code_verifier=verifier,
                             team_id=int(teams[0]), expires_at=utcnow() + timedelta(seconds=FLOW_SECONDS)))
        db.commit()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=")
    query = urlencode({"team_id": teams[0], "state": state, "code_challenge": challenge})
    response = RedirectResponse(PROVIDER + "authorize/?" + query, status_code=302)
    response.delete_cookie(AUTH_COOKIE, path="/", secure=True, httponly=True, samesite="strict")
    response.set_cookie(FLOW_COOKIE, browser, max_age=FLOW_SECONDS, secure=True, httponly=True,
                        path="/", samesite="strict")
    return response


async def _form(request):
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/x-www-form-urlencoded":
        return {}
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_FORM:
            return {}
        raw.extend(chunk)
    try:
        pairs = parse_qsl(raw.decode(), keep_blank_values=True, strict_parsing=True,
                          errors="strict", max_num_fields=2)
    except ValueError:
        return {}
    return dict(pairs) if sorted(k for k, _ in pairs) == ["code", "state"] else {}


def exchange(code, verifier, secret):
    with httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client:
        response = client.post(PROVIDER + "exchange/", headers={"Authorization": "Bearer " + secret},
                               data={"code": code, "code_verifier": verifier})
        if response.status_code != 200:
            raise ValueError("exchange failed")
        return response.json()


def _account(db, team_id, external_id, auto_team):
    binding = db.scalar(select(EcomosBinding).where(
        EcomosBinding.team_id == team_id,
        EcomosBinding.ecomos_user_id == external_id).with_for_update())
    if binding is not None:
        # Keep the owner's changes, including a disabled account or an empty profile.
        return binding, db.get(User, binding.user_id, with_for_update=True)
    if team_id != auto_team or not users_exist(db):
        return None, None

    login = f"ecomos-{team_id}-{external_id}"
    # A name collision (including an unlinked profile) is never proof of identity.
    if db.scalar(select(User.id).where(User.login == login)) is not None:
        return None, None
    salt, digest = hash_password(secrets.token_urlsafe(32))
    user = User(login=login, display_name=f"EcomOS · {external_id}", role="employee",
                password_salt=salt, password_hash=digest, active=True)
    db.add(user)
    db.flush()
    binding = EcomosBinding(team_id=team_id, ecomos_user_id=external_id, user_id=user.id)
    db.add_all([
        binding,
        UserAccessProfile(user_id=user.id, permissions_json=dump_profile(PRESETS["viewer"])),
        UserAccessEvent(actor_user_id=user.id, subject_user_id=user.id, action="ecomos_create"),
    ])
    db.flush()  # resolve() must see the read-only profile even with autoflush disabled.
    return binding, user


def _finish(request, sessions, form, settings):
    allowed = request.headers.getlist("origin") == [ECOMOS]
    browser = _browser(request)
    with sessions() as db:
        lock_write(db)
        revoke_token(db, request.cookies.get(AUTH_COOKIE))
        # Consume the browser's challenge before network I/O, even if exchange times out.
        attempt = db.execute(delete(EcomosAttempt).where(
            EcomosAttempt.browser_hash == browser, EcomosAttempt.expires_at > utcnow()
        ).returning(EcomosAttempt.state, EcomosAttempt.code_verifier, EcomosAttempt.team_id)).first() if (
            allowed and browser) else None
        db.commit()
    if not allowed:
        return _error(403, "Вход разрешён только из EcomOS.")
    state, code = form.get("state", ""), form.get("code", "")
    if (not attempt or not re.fullmatch(r"[A-Za-z0-9_-]{43}", state)
            or not hmac.compare_digest(attempt.state, state) or not code.strip()):
        return _error(400, "Запрос недействителен или устарел. Откройте CRM заново из EcomOS.")
    secret = settings.crm_sso_secret.get_secret_value()
    if not secret:
        return _error(503, "Вход из EcomOS ещё не настроен. Обратитесь к администратору.")
    try:
        identity = exchange(code, attempt.code_verifier, secret)
    except (httpx.HTTPError, ValueError):
        return _error(502, "Не удалось подтвердить вход. Откройте CRM заново из EcomOS.")
    if (not isinstance(identity, dict) or type(identity.get("team_id")) is not int
            or identity["team_id"] != attempt.team_id or type(identity.get("user_id")) is not int
            or not 0 < identity["user_id"] < 2**63):
        return _error(403, "EcomOS не подтвердил команду или сотрудника.")
    with sessions() as db:
        lock_write(db)
        try:
            binding, user = _account(db, attempt.team_id, identity["user_id"], settings.crm_sso_team_id)
        except IntegrityError:
            db.rollback()
            return _error(409, "Не удалось связать профиль. Откройте CRM заново из EcomOS.")
        if not user or not user.active or user.role not in ROLES:
            return _error(403, "Нет активной привязки сотрудника. Обратитесь к администратору CRM.")
        owner, permissions, _, _ = resolve(db, user)
        if owner or user.two_factor_json is not None:
            return _error(403, "Для этой учётной записи требуется обычный вход в CRM.")
        target = landing(permissions, owner)
        if not target:
            return _error(403, "У сотрудника нет доступных разделов CRM.")
        token = issue_session(db, user)
        db.flush()
        db.add(EcomosSession(token_hash=_digest(token), binding_id=binding.id))
        db.add(UserAccessEvent(actor_user_id=user.id, subject_user_id=user.id, action="ecomos_login"))
        db.commit()
    response = RedirectResponse(target, status_code=303)
    response.delete_cookie(FLOW_COOKIE, path="/", secure=True, httponly=True, samesite="strict")
    response.set_cookie(AUTH_COOKIE, token, max_age=SESSION_HOURS * 3600, secure=True,
                        httponly=True, path="/", samesite="strict")
    return response


async def callback(request, sessions, settings):
    form = await _form(request) if request.headers.getlist("origin") == [ECOMOS] else {}
    return await asyncio.to_thread(_finish, request, sessions, form, settings)
