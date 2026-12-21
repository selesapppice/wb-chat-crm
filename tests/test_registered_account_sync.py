"""Registered cabinet reads use disposable SQLite, synthetic identities and offline clients."""
import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from read_cabinet_fixture import bind_fixture, fixture_token_for
from app import case_services, infrastructure, main, services
from app.account_registry import registered_account_id
from app.config import Settings
from app.database import Base
from app.models import Account, CabinetRegistration, ChatReadCoverageStart, InternalWbAccountBinding, ProductSnapshot, ReviewSnapshot, SyncLog, SyncState
from app.secret_store import TokenStoreError
from app.source_status import source_panel
from app.reporting import get_report_db
from app.wb_product_client import CatalogPage


SID = UUID("b1e2c538-5340-4924-875a-919b88bfdd66")
OTHER = UUID("bcbbcc23-c6f7-479a-90e1-96548f711c09")
CAB = registered_account_id(SID)


def jwt(seller=SID, *, expired=False):
    claims = {"sid": str(seller), "exp": 1 if expired else 4_102_444_800}
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return "test." + encoded + ".offline"


@pytest.fixture
def local(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path/'accounts.sqlite'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    config = Settings(_env_file=None, app_mode="live", database_url="sqlite://", active_accounts="zhelezoglo,darashina",
                      backup_enabled=False, backup_directory=str(tmp_path), enable_internal_wb_capture=True,
                      wb_token_zhelezoglo=fixture_token_for("zhelezoglo"), wb_token_darashina=fixture_token_for("darashina"))
    secrets = {CAB: jwt()}
    monkeypatch.setattr(services, "load_token", secrets.get)
    monkeypatch.setattr(main, "SessionLocal", sessions)
    monkeypatch.setattr(main, "settings", config)
    with sessions.begin() as db:
        db.add_all([Account(id="zhelezoglo", name="Испытание З", token_env="TEST"),
                    Account(id="darashina", name="Испытание Д", token_env="TEST"),
                    Account(id="orphan", name="Вне реестра", token_env="TEST"),
                    Account(id=CAB, name="Новый кабинет", token_env="")])
        db.flush()
        bind_fixture(db, "zhelezoglo")
        bind_fixture(db, "darashina")
        db.add(CabinetRegistration(account_id=CAB, supplier_id=str(SID)))
    yield sessions, config, secrets
    engine.dispose()


def test_stored_token_is_rechecked_before_use(local, monkeypatch):
    _, settings, secrets = local
    for token, state, stored in [
        (None, "missing", False), ("broken", "invalid", True), (jwt(OTHER), "mismatch", True),
        (jwt(expired=True), "expired", True), (jwt(), "available", True),
    ]:
        secrets[CAB] = token
        cred = services.account_credential(settings, CAB)
        assert (cred.state, cred.stored) == (state, stored)
        assert services.account_token(settings, CAB) == (token if state == "available" else "")
        if token:
            assert token not in repr(cred)

    def unreadable(_):
        raise TokenStoreError("stored_token_unavailable")
    monkeypatch.setattr(services, "load_token", unreadable)
    cred = services.account_credential(settings, CAB)
    assert (cred.token, cred.stored, cred.state) == ("", None, "unreadable")


@pytest.mark.parametrize("source", ["feedback_links", "feedback_archive"])
def test_review_readers_respect_registered_and_disabled_accounts(local, monkeypatch, source):
    from app import communication_quota, wb_case_client
    from app.source_status import sync_one_official_source

    sessions, config, secrets = local
    calls = []

    class Client:
        def __init__(self, token, *_args):
            assert token == secrets[CAB]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def get_feedback(self, target, *, retry):
            calls.append(("detail", target, retry))
            return {"data": {"id": target, "parentFeedbackId": "parent", "text": "Updated",
                             "productValuation": 5, "productDetails": {"nmId": 123}}}

        async def list_archived_feedback_page(self, **params):
            calls.append(("archive", params))
            return [{"id": "archived", "text": "Old", "productValuation": 4}]

    monkeypatch.setattr(wb_case_client, "WBCaseClient", Client)
    monkeypatch.setattr(wb_case_client, "basic_wb_token", lambda _token: False)
    monkeypatch.setattr(communication_quota, "basic_wb_token", lambda _token: False)
    with sessions.begin() as db:
        db.add(ReviewSnapshot(account_id=CAB, feedback_id="parent", nm_id="123",
                              raw_json=json.dumps({"id": "parent", "childFeedbackId": "child"})))
    with sessions() as db:
        result = asyncio.run(sync_one_official_source(db, config, CAB, secrets[CAB], source))
        assert not result.get("skipped") and len(calls) == 1
        expected = "child" if source == "feedback_links" else "archived"
        assert db.scalar(select(ReviewSnapshot.id).where(ReviewSnapshot.account_id == CAB,
                                                         ReviewSnapshot.feedback_id == expected))
        db.get(Account, CAB).enabled = False
        db.get(Account, "zhelezoglo").enabled = False
        db.commit()
        for account_id in (CAB, "orphan", "zhelezoglo"):
            result = asyncio.run(sync_one_official_source(db, config, account_id, secrets[CAB], source))
            assert result["skipped"]
        assert len(calls) == 1


@pytest.mark.parametrize("source", ["feedback_links", "feedback_archive"])
def test_registered_review_readers_observe_shared_rate_limit(local, monkeypatch, source):
    from app import wb_case_client
    from app.source_status import sync_one_official_source

    sessions, config, secrets = local

    class ForbiddenClient:
        def __init__(self, *_args):
            pytest.fail("A shared 429 pause must prevent a WB request")

    monkeypatch.setattr(wb_case_client, "WBCaseClient", ForbiddenClient)
    with sessions.begin() as db:
        db.add(SyncState(account_id=CAB, source="questions", status="error",
                         last_sync_at=datetime.now(timezone.utc), last_error="HTTP 429"))
    with sessions() as db:
        result = asyncio.run(sync_one_official_source(db, config, CAB, secrets[CAB], source))
        assert result["skipped"]
        assert not db.scalar(select(SyncState.id).where(SyncState.account_id == CAB, SyncState.source == source))


@pytest.mark.parametrize(("loop", "worker"), [("background_sync_loop", "run_sync"), ("background_case_sync_loop", "run_case_sync")])
def test_each_background_loop_reads_registration_changes_and_survives_one_failure(local, monkeypatch, loop, worker):
    sessions, _, secrets = local
    seen = []
    second = registered_account_id(OTHER)

    async def read(cabinet):
        seen.append(cabinet)
        if cabinet == "darashina":
            raise RuntimeError("offline worker failed")
        return {"status": "success"}

    rounds = 0
    async def between_rounds(interval):
        nonlocal rounds
        if interval == 2:
            return
        rounds += 1
        if rounds == 2:
            raise asyncio.CancelledError
        assert sorted(seen) == sorted(["darashina", CAB, "zhelezoglo"])
        with sessions.begin() as db:
            db.get(Account, CAB).enabled = False
            db.add(Account(id=second, name="Поздняя регистрация", token_env=""))
            db.flush()
            db.add(CabinetRegistration(account_id=second, supplier_id=str(OTHER)))
        secrets[second] = jwt(OTHER)

    monkeypatch.setattr(main, worker, read)
    monkeypatch.setattr(main.settings, "cold_sync_interval_seconds", 0)
    monkeypatch.setattr(main.asyncio, "sleep", between_rounds)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(getattr(main, loop)())
    assert sorted(seen[:3]) == sorted(["darashina", CAB, "zhelezoglo"])
    assert sorted(seen[3:]) == sorted(["darashina", second, "zhelezoglo"])


def test_startup_begins_read_coverage_for_registered_accounts(local, monkeypatch):
    from app.models import User
    sessions, _, _ = local
    with sessions.begin() as db:
        # A configured CRM has an owner and does not require a first-login file.
        db.add(User(login="pilot-manager", display_name="Тест", role="manager", active=True,
                    password_salt="-", password_hash="-"))
        z = db.get(Account, "zhelezoglo")
        z.status, z.last_error = "error", "HTTP 401"
        db.add(SyncLog(account_id=z.id, started_at=datetime.now(timezone.utc), status="error"))
    async def idle():
        await asyncio.Event().wait()
    monkeypatch.setattr(main, "create_schema", lambda: None)
    monkeypatch.setattr(main, "background_sync_loop", idle)
    monkeypatch.setattr(main, "background_case_sync_loop", idle)

    async def start():
        async with main.lifespan(main.app):
            with sessions() as db:
                assert set(db.scalars(select(ChatReadCoverageStart.account_id))) == {CAB, "darashina", "zhelezoglo"}
                z = db.get(Account, "zhelezoglo")
                assert (z.status, z.last_error) == ("error", "HTTP 401")
    asyncio.run(start())


def test_registration_supplies_official_catalog_identity_without_f12_and_keeps_quota_scoped(local, monkeypatch):
    sessions, config, secrets = local
    calls = []

    class Catalog:
        def __init__(self, token, *_args, account_id):
            assert token == jwt()
            calls.append(account_id)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            pass
        async def get_cards_page(self, cursor):
            return CatalogPage(({"nmID": 3, "title": "Сохранённый товар"},), "2026-11-20T12:00:00Z", 3, 1)

    monkeypatch.setattr(case_services, "WBProductClient", Catalog)
    now = datetime.now(timezone.utc)
    with sessions.begin() as db:
        db.add(SyncState(account_id=CAB, source="feedbacks", status="error",
                         last_sync_at=now - timedelta(minutes=5), last_error="HTTP 429"))
    with sessions() as db:
        def view():
            return {r["id"]: r for r in source_panel(db, config, manager=True)["accounts"]}
        def sources(account):
            return {r["id"]: r for r in account["sources"]}

        accounts = view()
        assert set(accounts) == {CAB, "darashina", "zhelezoglo"}
        new = accounts[CAB]
        assert new["token_state"] == "available" and new["token_stored"] and not new["sid_confirmed"]
        own = sources(new)
        assert own["catalog"]["can_retry"] and own["adspower_f12"]["heartbeat_status"] == "profile_missing"
        assert not own["feedbacks"]["can_retry"] and own["feedbacks"]["retry_at"]
        assert sources(accounts["zhelezoglo"])["feedbacks"]["can_retry"]
        assert asyncio.run(case_services.sync_catalog_cache(db, config, CAB, secrets[CAB]))["catalog"] == 1
        assert calls == [CAB] and db.scalar(select(ProductSnapshot.account_id)) == CAB

        health = infrastructure.infrastructure_status(db, config)
        observed = next(r for r in health["accounts"] if r["id"] == CAB)
        assert sources(observed)["feedbacks"]["http_status"] == 429
        assert sources(observed)["questions"]["retry_at"] == sources(observed)["feedbacks"]["retry_at"]
        assert sources(observed)["questions"]["retry_at"] > now
        assert observed["name"] == "Новый кабинет" and not observed["sid_confirmed"]
        assert any(row["account_id"] == CAB and row["kind"] == "chat_message" for row in health["queues"])
        assert any(event["account_id"] == CAB and event["component"] == "feedbacks" for event in health["notifications"])
        assert not any(event["account_id"] == CAB and event["component"] == "adspower_f12" for event in health["notifications"])

        reg = db.get(CabinetRegistration, CAB)
        reg.adspower_profile_id = "offline-profile"
        db.commit()
        assert sources(view()[CAB])["adspower_f12"]["heartbeat_status"] == "unbound"
        infrastructure.inspect_and_record(sessions, config)
        assert any(event["account_id"] == CAB and event["component"] == "adspower_f12" and event["status"] == "active"
                   for event in infrastructure.infrastructure_status(db, config)["notifications"])
        db.add(InternalWbAccountBinding(account_id=CAB, supplier_id=str(OTHER)))
        db.commit()
        conflicting = view()[CAB]
        assert not conflicting["sid_confirmed"] and not sources(conflicting)["catalog"]["can_retry"]
        assert sources(conflicting)["adspower_f12"]["heartbeat_status"] == "unbound"
        assert asyncio.run(case_services.sync_catalog_cache(db, config, CAB, secrets[CAB]))["error"] == "wb_token_other_cabinet"
        assert calls == [CAB]
        secrets[CAB] = jwt(expired=True)
        invalid = view()[CAB]
        assert invalid["token_stored"] and not invalid["token_configured"] and invalid["token_state"] == "expired"
        assert not sources(invalid)["questions"]["can_retry"]
        reg.adspower_profile_id = None
        db.commit()
        assert sources(view()[CAB])["adspower_f12"]["heartbeat_status"] == "profile_missing"
        infrastructure.inspect_and_record(sessions, config)
        assert not any(event["account_id"] == CAB and event["component"] == "adspower_f12" and event["status"] == "active"
                       for event in infrastructure.infrastructure_status(db, config)["notifications"])


def test_source_and_technical_panels_require_current_profile_confirmation_and_own_heartbeat(local, monkeypatch, sign_in_pilot):
    sessions, config, _ = local
    config.wb_internal_bridge_secret = "test-bridge"
    monkeypatch.setattr(main, "auth_session_factory", sessions)
    monkeypatch.setattr(infrastructure, "get_settings", lambda: config)
    def database():
        with sessions() as db:
            yield db
    for dep in (main.get_db, get_report_db):
        monkeypatch.setitem(main.app.dependency_overrides, dep, database)
    client = TestClient(main.app, base_url="http://127.0.0.1:8123")
    auth = {"x-wb-bridge-secret": config.wb_internal_bridge_secret}
    profile_url = f"/api/local-settings/cabinets/{CAB}/adspower"

    def check(expected, confirmed):
        summary = client.get("/api/accounts?include_read_marks=false").json()
        bridge = next(a["internal_bridge"] for a in summary["accounts"] if a["id"] == CAB)
        assert bridge["paired"] is confirmed
        assert bridge["supplier_id"] == (str(SID) if confirmed else None)
        assert bridge["adspower_profile_configured"] == (expected != "profile_missing")
        for path in ("/api/source-status", "/api/infrastructure/status"):
            result = client.get(path)
            assert result.is_success
            cabinet = next(r for r in result.json()["accounts"] if r["id"] == CAB)
            f12 = next(r for r in cabinet["sources"] if r["id"] == "adspower_f12")
            assert (f12["heartbeat_status"], cabinet["sid_confirmed"]) == (expected, confirmed)

    def confirm(version):
        return client.post("/api/internal-wb/pair", headers=auth, json={
            "account_id": CAB, "supplier_id": str(SID), "profile_version": version, "confirm": True})

    def signal(version):
        return client.post("/api/internal-wb/heartbeat", headers=auth, json={
            "account_id": CAB, "supplier_id": str(SID), "profile_version": version,
            "session_id": str(UUID(int=version)), "sequence": 0})

    def ingest(version):
        return client.post("/api/internal-wb/ingest", headers=auth, json={
            "account_id": CAB, "supplier_id": str(SID), "profile_version": version,
            "event_id": "observation-" + str(version), "source_key": "feedback_internal",
            "request": {"host": "seller-reviews.wildberries.ru", "method": "GET",
                        "path": "/ns/fa-seller-api/reviews-ext-seller-portal/api/v3/feedbacks"},
            "response": {}})

    try:
        sign_in_pilot(client, sessions, "manager")
        assert client.put(profile_url, json={"profile_id": "first", "version": 0}).status_code == 403
        sign_in_pilot(client, sessions, "owner")
        # A historical binding alone proves neither the selected browser nor an active collector.
        with sessions.begin() as db:
            db.add(InternalWbAccountBinding(account_id=CAB, supplier_id=str(SID)))
        check("profile_missing", False)
        registry = "/api/internal-wb/registered-profiles"
        assert client.get(registry).status_code == 401
        assert client.get(registry, headers=auth).json()["profiles"] == []
        assert client.put(profile_url, json={"profile_id": "first", "version": 0}).is_success
        check("unbound", False)
        assert ingest(1).status_code == 403
        assert confirm(1).is_success
        assert client.get(registry, headers=auth).json()["profiles"] == [{
            "account_id": CAB, "supplier_id": str(SID), "profile_id": "first",
            "entity_name": "Новый кабинет", "profile_version": 1, "paired": True}]
        check("not_received", True)
        assert signal(1).is_success
        assert ingest(1).is_success
        check("online", True)
        assert client.put(profile_url, json={"profile_id": "second", "version": 1}).is_success
        check("unbound", False)
        assert signal(1).status_code == 403
        assert confirm(1).status_code == 409
        assert confirm(2).is_success
        check("not_received", True)
        assert ingest(1).status_code == 403
        assert ingest(2).is_success
        assert signal(2).is_success
        check("online", True)
        assert client.put(profile_url, json={"profile_id": "", "version": 2}).is_success
        check("profile_missing", False)
    finally:
        client.close()
