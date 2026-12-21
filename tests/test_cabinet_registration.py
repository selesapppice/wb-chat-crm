"""Local manager registration and secret handling on isolated SQLite connections."""

import base64
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import main, services
from app.config import Settings
from app.database import Base
from app.models import Account, CabinetRegistration, CrmOwner, InternalWbAccountBinding, User
from app.user_auth import AUTH_COOKIE, issue_session


CABINETS = "/api/local-settings/cabinets"
TOKENS = "/api/local-settings/api-tokens"
SID = "12345678-1234-4234-8234-123456789abc"
OTHER = "87654321-1234-4234-8234-123456789abc"
CAB = "wb_" + UUID(SID).hex
REGISTRATION = {"name": "ИП Пример", "supplier_id": SID}


def fixture_token(sid, expiry=4102444800):
    payload = json.dumps({"sid": sid, "exp": expiry}).encode()
    encoded = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    return f"test.{encoded}.unsigned"


@pytest.fixture
def registry(tmp_path, monkeypatch, owner_step_ready):
    url = f"sqlite:///{tmp_path / 'registration.sqlite3'}"
    engine = create_engine(url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    with sessions.begin() as db:
        db.add(Account(id="zhelezoglo", name="Пилот", token_env="TEST"))

    def database():
        with sessions() as db:
            yield db

    saved = {}
    settings = Settings(_env_file=None, database_url=url, app_mode="demo", active_accounts="zhelezoglo",
                        wb_token_zhelezoglo="", wb_token_darashina="", wb_token_pobeda="")
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "auth_session_factory", sessions)
    monkeypatch.setitem(main.app.dependency_overrides, main.get_db, database)
    monkeypatch.setattr(services, "load_token", saved.get)
    monkeypatch.setattr(main, "save_token", saved.__setitem__)
    monkeypatch.setattr(main, "delete_token", saved.pop)
    clients = []

    def client(role="owner"):
        """role="owner": another browser session of the single CRM owner; "manager" is not the owner."""
        # No lifespan: no background workers, backup or connection to WB.
        http = TestClient(main.app, base_url="http://127.0.0.1:8137")
        clients.append(http)
        if role:
            with sessions.begin() as db:
                owner = db.get(CrmOwner, 1) if role == "owner" else None
                user = db.get(User, owner.user_id) if owner else None
                if user is None:
                    user = User(login=f"user{len(clients)}", display_name=role, role="manager" if role == "owner" else role,
                                active=True, password_salt="-", password_hash="-")
                    db.add(user)
                    db.flush()
                    if role == "owner":
                        db.add(CrmOwner(singleton=1, user_id=user.id, claimed_via="first_setup"))
                http.cookies.set(AUTH_COOKIE, issue_session(db, user))
        return http

    try:
        yield client, sessions, saved
    finally:
        for http in clients:
            http.close()
        engine.dispose()


def test_registration_requires_local_manager_even_before_setup(registry):
    client, sessions, saved = registry
    public = client(None)
    assert public.post(CABINETS, json=REGISTRATION).status_code == 403
    employee = client("employee")
    assert public.post(CABINETS, json=REGISTRATION).status_code == 401
    assert employee.post(CABINETS, json=REGISTRATION).status_code == 403
    assert client("manager").post(CABINETS, json=REGISTRATION).status_code == 403  # Not the owner.
    manager = client()
    assert manager.post(CABINETS, json=REGISTRATION, headers={"Origin": "http://localhost:8120"}).status_code == 403
    assert manager.post(CABINETS, json={**REGISTRATION, "name": "  "}).status_code == 422
    assert manager.post(CABINETS, json={**REGISTRATION, "supplier_id": "bad"}).status_code == 422
    with sessions() as db:
        assert db.get(Account, CAB) is None
    assert not saved


def test_repeat_registration_preserves_owner_and_disallows_conflicting_identities(registry):
    client, sessions, saved = registry
    manager, other = client(), client()
    first = manager.post(CABINETS, json={**REGISTRATION, "name": " ИП Пример ", "supplier_id": SID.upper()})
    assert first.json() == {"account_id": CAB, "name": "ИП Пример", "created": True, "configured": False}
    assert other.post(CABINETS, json=REGISTRATION).json()["created"] is False
    for name, sid, reason in (
        ("Другой кабинет", SID, "supplier_id_in_use"),
        ("ип пример", OTHER, "cabinet_name_in_use"),
        ("ПИЛОТ", OTHER, "cabinet_name_in_use"),
    ):
        conflict = other.post(CABINETS, json={"name": name, "supplier_id": sid})
        assert conflict.status_code == 409 and conflict.json()["detail"] == reason
    with sessions() as db:
        registration = db.scalars(select(CabinetRegistration)).one()
        assert registration.registered_by == db.scalar(select(User.id).where(User.login == "user1"))
        assert registration.supplier_id == SID and db.get(Account, CAB).enabled
    assert not saved


@pytest.mark.parametrize("source", ["stored_token", "expired_token", "binding"])
def test_pilot_sid_cannot_be_registered_as_a_second_cabinet(registry, source):
    client, sessions, saved = registry
    if source != "binding":
        saved["zhelezoglo"] = fixture_token(SID, expiry=1) if source == "expired_token" else fixture_token(SID)
    else:
        with sessions.begin() as db:
            db.add(InternalWbAccountBinding(account_id="zhelezoglo", supplier_id=SID))
    response = client().post(CABINETS, json=REGISTRATION)
    assert response.status_code == 409 and response.json()["detail"] == "supplier_id_in_use"
    with sessions() as db:
        assert db.get(Account, CAB) is None


@pytest.mark.parametrize("second_sid", [SID, OTHER])
def test_concurrent_registrations_have_one_owner_and_no_orphans(registry, second_sid):
    client, sessions, _ = registry
    managers = [client(), client()]
    start = Barrier(2, timeout=10)

    def register(http, sid):
        start.wait()
        return http.post(CABINETS, json={**REGISTRATION, "supplier_id": sid})

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(register, managers, (SID, second_sid)))
    assert sorted(r.status_code for r in responses) == ([200, 200] if second_sid == SID else [200, 409])
    created = [r.json()["account_id"] for r in responses if r.json().get("created")]
    with sessions() as db:
        registration = db.scalars(select(CabinetRegistration)).one()
        assert created == [registration.account_id]
        assert set(db.scalars(select(Account.id))) == {"zhelezoglo", registration.account_id}


def test_registered_token_scoping_and_disabled_account(registry):
    client, sessions, saved = registry
    manager, employee = client(), client("employee")
    assert manager.post(CABINETS, json=REGISTRATION).is_success
    token = fixture_token(SID)
    body = {"account_id": CAB, "token": token}
    assert employee.post(TOKENS, json=body).status_code == 403
    deputy = client("manager")
    assert deputy.post(TOKENS, json=body).status_code == 403
    assert deputy.get(TOKENS).json()["can_manage_tokens"] is False
    assert manager.post(TOKENS, json={**body, "account_id": "zhelezoglo"}).status_code == 409
    assert not saved
    accepted = manager.post(TOKENS, json=body)
    assert accepted.is_success and accepted.json()["verification_source"] == "registered_sid"
    assert token not in accepted.text
    for bad, reason in ((fixture_token(OTHER), "wb_token_other_cabinet"), (fixture_token(SID, 1), "wb_token_expired")):
        rejected = manager.post(TOKENS, json={**body, "token": bad})
        assert rejected.status_code == 422 and rejected.json()["detail"] == reason
        assert bad not in rejected.text
    status = employee.get(TOKENS)
    assert token not in status.text and status.json()["can_manage_tokens"] is False
    cabinet = next(row for row in status.json()["accounts"] if row["id"] == CAB)
    assert cabinet["configured"] and cabinet["token_sid_registered"] and not cabinet["adspower_paired"]
    with sessions.begin() as db:
        db.get(Account, CAB).enabled = False
    assert manager.post(CABINETS, json=REGISTRATION).status_code == 409
    assert manager.post(TOKENS, json=body).status_code == 404
    assert manager.delete(f"{TOKENS}/{CAB}").status_code == 404
    assert CAB not in {row["id"] for row in manager.get(TOKENS).json()["accounts"]}
    assert saved == {CAB: token}


def test_invalid_request_body_never_echoes_token(registry):
    client, _, saved = registry
    manager = client()
    marker = "test-sensitive-value"
    for payload in ({"token": marker}, {"account_id": CAB, "token": [marker]},
                    {"account_id": CAB, "token": marker * 1100}):
        response = manager.post(TOKENS, json=payload)
        assert response.status_code == 422
        assert marker not in response.text
    assert not saved
