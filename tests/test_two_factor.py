"""Local TOTP login through the HTTP layer, with no live CRM, browser or WB profile."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import hmac
import os
import sqlite3
from threading import Barrier
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import main, two_factor, user_auth
from app.config import Settings
from app.database import Base


URL = "/api/auth/2fa"
PASSWORD = "synthetic-password-123"
REPLACEMENT = "replacement-password-123"


def test_six_digit_totp_matches_rfc_6238_appendix_b():
    key = b"12345678901234567890"
    for seconds, value in ((59, "287082"), (1111111109, "081804"),
                           (1234567890, "005924"), (20000000000, "353130")):
        assert two_factor._totp(key, seconds // 30) == value


def totp(key, seconds):
    """Independent authenticator, using the actual Base32 string given to the user."""
    secret = base64.b32decode(key + "=" * (-len(key) % 8))
    mac = hmac.digest(secret, (seconds // 30).to_bytes(8, "big"), "sha1")
    pos = mac[-1] & 15
    number = int.from_bytes(mac[pos:pos + 4], "big") & 0x7fffffff
    return f"{number % 1_000_000:06d}"


def incorrect(key, seconds):
    acceptable = {totp(key, seconds + i * 30) for i in (-1, 0, 1)}
    return next(f"{i:06d}" for i in range(4) if f"{i:06d}" not in acceptable)


def login(client, code=None, *, login="worker", password=PASSWORD):
    payload = {"login": login, "password": password}
    if code is not None:
        payload["code"] = code
    return client.post("/api/auth/login", json=payload)


def start(client, password=PASSWORD):
    response = client.post(URL + "/start", json={"password": password})
    assert response.status_code == 200
    assert "no-store" in response.headers["cache-control"]
    data = response.json()
    assert data["expires_in"] == 600 and data["issuer"]
    assert data["login"] == client.get("/api/auth/me").json()["user"]["login"]
    assert password not in response.text
    return data["secret"]


def confirm(client, code, password=PASSWORD):
    return client.post(URL + "/confirm", json={"password": password, "code": code})


def enroll(client, now):
    key = start(client)
    result = confirm(client, totp(key, now))
    assert result.status_code == 200
    assert "no-store" in result.headers["cache-control"]
    assert key not in result.text and result.json()["enabled"] is True
    backups = result.json()["recovery_codes"]
    assert len(backups) >= 2 and len(set(backups)) == len(backups)
    assert all(len(code) >= 10 for code in backups)
    return key, backups


@pytest.fixture
def crm(tmp_path, monkeypatch):
    path = tmp_path / "synthetic-2fa.db"
    url = f"sqlite:///{path.as_posix()}"
    engine = create_engine(url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, autoflush=False, expire_on_commit=False)

    def database():
        with sessions() as db:
            yield db

    monkeypatch.setitem(main.app.dependency_overrides, main.get_db, database)
    monkeypatch.setattr(main, "settings", Settings(
        _env_file=None, app_mode="demo", database_url=url, active_accounts="",
        backup_enabled=False, allow_send_messages=False, enable_internal_wb_capture=False,
    ))
    monkeypatch.setattr(main, "auth_session_factory", sessions)
    monkeypatch.setattr(main, "SessionLocal", sessions)
    monkeypatch.setattr(user_auth, "_ATTEMPTS", {})
    clients = []

    def browser():
        client = TestClient(main.app, base_url="http://127.0.0.1:8111")
        clients.append(client)
        return client

    env = SimpleNamespace(now=1_884_000_000, path=path, browser=browser, boss=browser(), worker=browser())
    monkeypatch.setattr(two_factor, "now_seconds", lambda: env.now)
    if os.name != "nt":
        # The production laptop exercises real Windows DPAPI. Other CI hosts use a stand-in.
        def transform(user_id, data):
            mask = hashlib.shake_256(str(user_id).encode()).digest(len(data))
            return bytes(a ^ b for a, b in zip(data, mask))
        monkeypatch.setattr(two_factor, "protect", transform)
        monkeypatch.setattr(two_factor, "unprotect", transform)
    try:
        assert env.boss.post("/api/auth/setup", json={
            "login": "boss", "display_name": "Руководитель", "password": PASSWORD,
        }).status_code == 201
        created = env.boss.post("/api/auth/users", json={
            "login": "worker", "display_name": "Сотрудник", "password": PASSWORD, "role": "employee",
        })
        assert created.status_code == 201
        env.uid = created.json()["id"]
        assert login(env.worker).status_code == 200
        yield env
    finally:
        for client in clients:
            client.close()
        engine.dispose()


def test_setup_requires_owner_password_origin_current_session_and_fresh_code(crm):
    guest = crm.browser()
    assert guest.get(URL).status_code == 401
    assert guest.post(URL + "/start", json={"password": PASSWORD}).status_code == 401
    assert crm.worker.get(URL).json()["enabled"] is False
    assert crm.worker.post(URL + "/start", json={"password": PASSWORD},
                           headers={"Origin": "https://untrusted.invalid"}).status_code == 403
    assert crm.worker.post(URL + "/start", json={"password": REPLACEMENT}).status_code == 401
    key = start(crm.worker)
    assert crm.worker.get(URL).json()["enabled"] is False
    assert login(guest).status_code == 200
    assert confirm(guest, totp(key, crm.now)).status_code == 409
    assert confirm(crm.boss, totp(key, crm.now)).status_code == 409
    assert confirm(crm.worker, totp(key, crm.now), REPLACEMENT).status_code == 401
    assert confirm(crm.worker, incorrect(key, crm.now)).status_code == 401
    crm.now += 601
    assert confirm(crm.worker, totp(key, crm.now)).status_code == 409
    assert crm.worker.get(URL).json()["enabled"] is False
    assert crm.boss.get(URL).json()["enabled"] is False


def test_login_rejects_replay_and_never_returns_secrets_or_a_partial_session(crm):
    stale = crm.browser()
    assert login(stale).status_code == 200
    key, codes = enroll(crm.worker, crm.now)
    assert stale.get("/api/auth/me").status_code == 401
    status = crm.worker.get(URL)
    assert status.json()["enabled"] is True and status.json()["recovery_remaining"] == len(codes)
    assert crm.worker.post(URL + "/start", json={"password": PASSWORD}).status_code == 409
    assert crm.boss.get(URL).json()["enabled"] is False
    guest = crm.browser()
    missing = login(guest)
    assert missing.status_code == 401 and missing.json()["detail"] == "second_factor_required"
    wrong_password = login(guest, password=REPLACEMENT)
    assert wrong_password.status_code == 401 and "second_factor_required" not in wrong_password.text
    for code in (incorrect(key, crm.now), totp(key, crm.now)):
        bad = login(guest, code)
        assert bad.status_code == 401 and bad.json()["detail"] == "invalid_second_factor"
        assert user_auth.AUTH_COOKIE not in guest.cookies
        assert guest.get("/api/auth/me").status_code == 401
    crm.now += 90
    assert login(guest, totp(key, crm.now - 30)).status_code == 200
    other = crm.browser()
    assert login(other, totp(key, crm.now - 30)).status_code == 401
    assert login(other, totp(key, crm.now + 30)).status_code == 200
    assert login(crm.browser(), totp(key, crm.now)).status_code == 401
    exposed = status.text + crm.boss.get("/api/auth/users").text + guest.get("/api/auth/me").text
    persisted = crm.path.read_bytes()
    for value in [key, *codes]:
        assert value not in exposed
        assert value.encode() not in persisted
        assert value.replace("-", "").encode() not in persisted
    assert base64.b32decode(key + "=" * (-len(key) % 8)) not in persisted


def test_backup_is_single_use_and_disable_revokes_other_sessions(crm):
    key, codes = enroll(crm.worker, crm.now)
    guest = crm.browser()
    assert login(guest, codes[0], password=REPLACEMENT).status_code == 401
    assert login(guest, codes[0]).status_code == 200
    assert login(crm.browser(), codes[0]).status_code == 401
    assert crm.worker.get(URL).json()["recovery_remaining"] == len(codes) - 1
    for password, code in ((PASSWORD, incorrect(key, crm.now)), (REPLACEMENT, codes[1]), (PASSWORD, codes[0])):
        assert crm.worker.post(URL + "/disable", json={"password": password, "code": code}).status_code == 401
    assert crm.worker.get(URL).json()["enabled"] is True
    response = crm.worker.post(URL + "/disable", json={"password": PASSWORD, "code": codes[1]})
    assert response.status_code == 200 and response.json()["enabled"] is False
    assert guest.get("/api/auth/me").status_code == 401
    assert crm.worker.get(URL).json()["recovery_remaining"] == 0
    assert login(crm.browser()).status_code == 200


def test_password_change_cannot_bypass_enabled_factor(crm):
    key, _ = enroll(crm.worker, crm.now)
    assert crm.boss.patch(f"/api/auth/users/{crm.uid}", json={"password": REPLACEMENT}).status_code == 200
    assert crm.worker.get(URL).status_code == 401
    crm.now += 60
    code = totp(key, crm.now)
    assert login(crm.browser(), code).status_code == 401
    assert login(crm.browser(), password=REPLACEMENT).json()["detail"] == "second_factor_required"
    assert login(crm.browser(), code, password=REPLACEMENT).status_code == 200


def test_password_change_disarms_unconfirmed_setup(crm):
    key = start(crm.worker)
    assert crm.boss.patch(f"/api/auth/users/{crm.uid}", json={"password": REPLACEMENT}).status_code == 200
    with closing(sqlite3.connect(crm.path)) as db:
        assert db.execute("SELECT two_factor_json FROM users WHERE id = ?", (crm.uid,)).fetchone() == (None,)
    guest = crm.browser()
    assert login(guest, password=REPLACEMENT).status_code == 200
    assert confirm(guest, totp(key, crm.now), REPLACEMENT).status_code == 409
    assert guest.get(URL).json()["enabled"] is False


def test_second_factor_rate_limit_survives_valid_password_and_is_per_employee(crm):
    key, backups = enroll(crm.worker, crm.now)
    guest = crm.browser()
    bad = incorrect(key, crm.now)
    for _ in range(user_auth._LOGIN_MAX_FAILURES):
        assert login(guest, bad).status_code == 401
    assert login(guest, backups[0]).status_code == 429
    assert guest.get("/api/auth/me").status_code == 401
    assert login(crm.browser(), login="boss").status_code == 200


def test_missing_windows_key_keeps_backup_available_without_password_only_fallback(crm, monkeypatch):
    key, backups = enroll(crm.worker, crm.now)
    crm.now += 60

    def no_windows_key(*args):
        raise OSError("synthetic decryption failure")

    monkeypatch.setattr(two_factor, "unprotect", no_windows_key)
    guest = crm.browser()
    assert login(guest).status_code == 401
    assert login(guest, totp(key, crm.now)).status_code == 503
    assert guest.get("/api/auth/me").status_code == 401
    assert login(guest, backups[0]).status_code == 200


def test_corrupt_credentials_fail_closed_instead_of_password_only_login(crm):
    enroll(crm.worker, crm.now)
    with closing(sqlite3.connect(crm.path)) as db:
        db.execute("UPDATE users SET two_factor_json = ? WHERE id = ?", ("{broken", crm.uid))
        db.commit()
    guest = crm.browser()
    assert login(guest).status_code == 503
    assert guest.get("/api/auth/me").status_code == 401


@pytest.mark.parametrize("backup", [True, False])
def test_only_one_parallel_login_can_redeem_the_same_code(crm, backup):
    key, codes = enroll(crm.worker, crm.now)
    crm.now += 60
    code = codes[0] if backup else totp(key, crm.now)
    ready = Barrier(2)

    def redeem(client):
        ready.wait(timeout=10)
        return login(client, code).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(redeem, [crm.browser(), crm.browser()])) == [200, 401]


def test_developer_can_secure_only_their_own_login(crm):
    assert crm.boss.post("/api/auth/users", json={
        "login": "developer", "display_name": "Разработчик", "password": PASSWORD, "role": "developer",
    }).status_code == 201
    developer = crm.browser()
    assert login(developer, login="developer").status_code == 200
    key, _ = enroll(developer, crm.now)
    assert developer.get(URL).json()["enabled"] is True
    assert developer.get("/api/auth/users").status_code == 403
    assert developer.get("/api/accounts").status_code == 403
    assert crm.worker.get(URL).json()["enabled"] is False
    crm.now += 60
    response = developer.post(URL + "/disable", json={"password": PASSWORD, "code": totp(key, crm.now)})
    assert response.status_code == 200 and response.json()["enabled"] is False
