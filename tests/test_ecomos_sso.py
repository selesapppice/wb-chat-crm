from base64 import urlsafe_b64encode
from hashlib import sha256
import re
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from app import ecomos_sso as sso, main, request_guard
from app.config import Settings
from app.database import Base
from app.models import (CrmOwner, EcomosAttempt, EcomosBinding, EcomosSession,
                        User, UserAccessEvent, UserAccessProfile, UserSession, utcnow)
from app.user_auth import AUTH_COOKIE, issue_session, principal_for_token

HOST = "https://crm.ecom-group.ru"
PARENT = "https://ecom-group.ru"
ORIGIN = {"Origin": PARENT}
TEST_SECRET = "test-only"


@pytest.fixture
def login(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'crm.db').as_posix()}", connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def foreign_keys(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")

    tables = [User, CrmOwner, UserAccessProfile, UserAccessEvent, UserSession,
              EcomosBinding, EcomosSession, EcomosAttempt]
    Base.metadata.create_all(engine, tables=[model.__table__ for model in tables])
    sessions = sessionmaker(engine, autoflush=False, expire_on_commit=False)
    settings = Settings(_env_file=None, app_mode="live", public_origin="https://crm.test",
                        crm_sso_secret=SecretStr(TEST_SECRET))
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(request_guard, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "auth_session_factory", sessions)

    def dependency():
        with sessions() as db:
            yield db

    monkeypatch.setitem(main.app.dependency_overrides, main.get_db, dependency)
    with sessions.begin() as db:
        for i in [1, 2]:
            db.add(User(id=i, login=f"worker{i}", display_name=f"Worker {i}", role="employee",
                        password_hash="unused", password_salt="unused"))
        db.flush()
        db.add(EcomosBinding(team_id=7, ecomos_user_id=42, user_id=1))
        db.add(EcomosBinding(team_id=8, ecomos_user_id=42, user_id=2))
        old = issue_session(db, db.get(User, 2))

    client = TestClient(main.app, base_url=HOST, follow_redirects=False)
    client.cookies.set(AUTH_COOKIE, old, domain=sso.CRM_HOST, path="/")
    calls = []

    def exchange(code, verifier, secret):
        calls.append((code, verifier, secret))
        return {"team_id": 7, "user_id": 42}

    monkeypatch.setattr(sso, "exchange", exchange)
    try:
        yield client, sessions, old, calls
    finally:
        client.close()
        engine.dispose()


def start(client):
    response = client.get(sso.START, params={"team_id": 7})
    assert response.status_code == 302
    assert response.headers["content-security-policy"] == "frame-ancestors " + PARENT
    assert "x-frame-options" not in response.headers
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "no-store" in response.headers["cache-control"]
    url = response.headers["location"]
    assert url.split("?")[0] == PARENT + "/api/v1/accounts/crm/authorize/"
    params = parse_qs(urlsplit(url).query)
    assert set(params) == {"team_id", "state", "code_challenge"}
    assert params["team_id"] == ["7"]
    assert re.fullmatch(r"[a-zA-Z0-9_-]{43}", params["state"][0])
    assert re.fullmatch(r"[a-zA-Z0-9_-]{43}", params["code_challenge"][0])
    return {"state": params["state"][0], "code": "test-code+&/"}, params["code_challenge"][0]


def test_first_team_login_creates_viewer_and_keeps_later_changes(login, monkeypatch):
    client, sessions, _, _ = login
    main.settings.crm_sso_team_id = 7
    monkeypatch.setattr(sso, "exchange", lambda *_: {"team_id": 7, "user_id": 99, "role": "manager"})

    def enter():
        form, _ = start(client)
        return client.post(sso.CALLBACK, data=form, headers=ORIGIN)

    assert enter().status_code == 303
    initial = client.get("/api/auth/me").json()["user"]
    assert initial["login"] == "ecomos-7-99"
    assert not initial["is_owner"]
    assert set(initial["permissions"]) == {"chats", "analytics", "reports", "reports.all", "read_only"}
    assert client.post("/api/chats/1/read", headers={"Origin": HOST}).status_code == 403
    assert client.get("/api/auth/users").status_code == 403
    assert client.get("/api/infrastructure/status").status_code == 403
    assert client.get("/api/report-period.xlsx").status_code == 403
    uid = initial["id"]
    with sessions.begin() as db:
        profile = db.get(UserAccessProfile, uid)
        profile.permissions_json = '["reviews","read_only"]'
    result = enter()
    assert result.status_code == 303 and result.headers["location"] == "/workspace?section=reviews"
    assert client.get("/api/auth/me").json()["user"]["id"] == uid
    with sessions.begin() as db:
        db.get(User, uid).active = False
    assert enter().status_code == 403
    assert client.get("/api/auth/me").status_code == 401
    with sessions() as db:
        assert len(db.scalars(select(User.id)).all()) == 3
        assert db.scalars(select(EcomosBinding.user_id).where(EcomosBinding.ecomos_user_id == 99)).all() == [uid]
        events = db.scalars(select(UserAccessEvent.action).where(UserAccessEvent.subject_user_id == uid)).all()
        assert events.count("ecomos_create") == 1 and events.count("ecomos_login") == 2


@pytest.mark.parametrize("reason", ["unset", "another-team", "collision", "wrong-team", "exchange-failed"])
def test_no_auto_profile_without_verified_membership(login, monkeypatch, reason):
    client, sessions, _, _ = login
    main.settings.crm_sso_team_id = {"unset": None, "another-team": 8}.get(reason, 7)
    if reason == "collision":
        with sessions.begin() as db:
            db.get(User, 1).login = "ecomos-7-99"

    def exchange(*args):
        if reason == "exchange-failed":
            raise httpx.ReadTimeout("test")
        return {"team_id": 8 if reason == "wrong-team" else 7, "user_id": 99}

    monkeypatch.setattr(sso, "exchange", exchange)
    form, _ = start(client)
    result = client.post(sso.CALLBACK, data=form, headers=ORIGIN)
    assert result.status_code == (502 if reason == "exchange-failed" else 403)
    assert AUTH_COOKIE not in client.cookies
    with sessions() as db:
        assert set(db.scalars(select(User.id))) == {1, 2}
        assert not db.scalar(select(EcomosBinding).where(EcomosBinding.ecomos_user_id == 99))
        assert not db.scalar(select(UserAccessProfile))


def test_login_uses_pkce_revokes_prior_session_and_keeps_permissions(login):
    client, sessions, old, calls = login
    main.settings.crm_sso_team_id = 7
    form, challenge = start(client)
    with sessions() as db:
        attempt = db.scalar(select(EcomosAttempt))
        verifier = attempt.code_verifier
        assert attempt.team_id == 7 and attempt.state == form["state"]
        assert re.fullmatch("[a-zA-Z0-9_-]{43}", verifier)
        assert verifier != form["state"]
        assert urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=") == challenge
        assert not principal_for_token(db, old)
    assert verifier not in str(client.cookies)
    response = client.post(sso.CALLBACK, data=form, headers=ORIGIN)
    assert response.status_code == 303 and response.headers["location"] == "/"
    assert calls == [(form["code"], verifier, TEST_SECRET)]
    assert sso.FLOW_COOKIE not in client.cookies
    token = client.cookies[AUTH_COOKIE]
    assert token != old
    cookie = next(c for c in response.headers.get_list("set-cookie") if c.startswith(AUTH_COOKIE + "="))
    assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=strict" in cookie
    with sessions() as db:
        assert db.scalar(select(EcomosAttempt)) is None
        assert db.scalar(select(EcomosSession)).binding_id == db.scalar(
            select(EcomosBinding.id).where(EcomosBinding.team_id == 7))
        principal = principal_for_token(db, token)
        assert principal.id == 1 and not principal.is_owner and not principal.can("manage_users")
        assert principal.can("chats.send") and not principal.can("read_only")
    assert client.get("/api/auth/me").status_code == 200
    assert client.post("/api/auth/logout", headers=ORIGIN).status_code == 403
    assert client.post("/api/auth/logout", headers={"Origin": HOST}).status_code == 200


@pytest.mark.parametrize("team", ["", "0", "-1", "7.0", "7&team_id=8", "a", "99999999999999999999"])
def test_invalid_team(login, team):
    client, _, _, calls = login
    assert client.get(sso.START + "?team_id=" + team).status_code == 400
    assert AUTH_COOKIE not in client.cookies and not calls


@pytest.mark.parametrize("problem", [
    "origin", "expired", "missing", "state", "replay", "other-browser", "replaced", "oversize", "duplicate",
    "wrong-team", "not-bound", "no-secret", "timeout", "disabled", "owner", "totp", "bad-mfa", "wrong-type", "bad-response",
])
def test_failure_never_shows_old_user(login, problem, monkeypatch):
    client, sessions, old, calls = login
    form, _ = start(client)
    browser = client.cookies[sso.FLOW_COOKIE]
    headers = ORIGIN
    if problem == "origin":
        headers = {"Origin": PARENT + ".invalid"}
    if problem == "expired":
        with sessions.begin() as db:
            db.scalar(select(EcomosAttempt)).expires_at = utcnow()
    if problem == "missing":
        del form["code"]
    if problem == "state":
        form["state"] = "A" * 43
    if problem == "other-browser":
        client.cookies.clear()
    if problem == "replaced":
        second, _ = start(client)
        assert form["state"] != second["state"]
    if problem == "oversize":
        form["code"] = "a" * 8200
    if problem == "duplicate":
        form["code"] = ["one", "two"]
    if problem == "no-secret":
        main.settings.crm_sso_secret = SecretStr("")
    if problem in ("disabled", "owner", "totp", "bad-mfa"):
        with sessions.begin() as db:
            if problem == "disabled":
                db.get(User, 1).active = False
            if problem == "owner":
                db.add(CrmOwner(singleton=1, user_id=1, claimed_via="setup"))
            if problem == "bad-mfa":
                db.get(User, 1).two_factor_json = "bad"
            if problem == "totp":
                db.get(User, 1).two_factor_json = '{"state":"active"}'
    if problem in ("wrong-team", "not-bound", "timeout", "wrong-type", "bad-response"):
        def fail(*args):
            calls.append(args)
            with sessions() as db:
                assert not db.scalar(select(EcomosAttempt))
            if problem == "timeout":
                raise httpx.ReadTimeout("private error")
            if problem == "bad-response":
                return None
            return {"team_id": 8 if problem == "wrong-team" else 7,
                    "user_id": 99 if problem == "not-bound" else True if problem == "wrong-type" else 42}
        monkeypatch.setattr(sso, "exchange", fail)
    if problem == "replay":
        assert client.post(sso.CALLBACK, data=form, headers=headers).status_code == 303
        client.cookies.set(sso.FLOW_COOKIE, browser, domain=sso.CRM_HOST, path="/")
    else:
        with sessions.begin() as db:
            token = issue_session(db, db.get(User, 2))
        client.cookies.set(AUTH_COOKIE, token, domain=sso.CRM_HOST, path="/")
    response = client.post(sso.CALLBACK, data=form, headers=headers)
    assert response.status_code in {400, 403, 502, 503}
    assert "private error" not in response.text and TEST_SECRET not in response.text
    assert AUTH_COOKIE not in client.cookies and sso.FLOW_COOKIE not in client.cookies
    assert client.get("/api/auth/me").status_code == 401
    with sessions() as db:
        assert db.scalar(select(UserSession).where(UserSession.revoked_at.is_(None))) is None
    if problem in ("timeout", "replay"):
        client.cookies.set(sso.FLOW_COOKIE, browser, domain=sso.CRM_HOST, path="/")
        assert client.post(sso.CALLBACK, data=form, headers=ORIGIN).status_code == 400
        assert len(calls) == 1
    elif problem in ("origin", "expired", "missing", "state", "other-browser", "replaced",
                     "oversize", "duplicate", "no-secret"):
        assert not calls


@pytest.mark.parametrize("base", ["https://crm.test", "http://crm.ecom-group.ru", "https://crm.ecom-group.ru.invalid"])
def test_only_dedicated_https_host(login, base):
    client, _, _, _ = login
    assert client.get(base + sso.START + "?team_id=7").status_code == 404
    assert client.post(base + sso.CALLBACK, headers=ORIGIN).status_code == 404
    assert client.get(base + "/").headers["x-frame-options"] == "DENY"


def test_server_exchange_is_form_encoded(monkeypatch):
    def send(self, request, **kwargs):
        assert request.method == "POST"
        assert str(request.url) == PARENT + "/api/v1/accounts/crm/exchange/"
        assert request.headers["authorization"] == "Bearer " + TEST_SECRET
        assert request.headers["content-type"] == "application/x-www-form-urlencoded"
        assert parse_qs(request.content.decode()) == {"code": ["once+/="], "code_verifier": ["proof"]}
        assert not self.follow_redirects
        return httpx.Response(200, json={"team_id": 7, "user_id": 42})

    monkeypatch.setattr(httpx.Client, "send", send)
    assert sso.exchange("once+/=", "proof", TEST_SECRET)["team_id"] == 7
