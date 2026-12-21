"""Offline tests of the local AdsPower bridge protocol and its infrastructure evidence."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import bridge_heartbeat as heart
from app import infrastructure, internal_bridge, local_backup, main
from app.config import Settings
from app.database import Base, migrate_sqlite_schema
from app.internal_bridge import pair
from app.models import (Account, InfrastructureIncident, InternalWbAccountBinding, InternalWbBridgeSession,
                        InternalWbObservation, SellerFeedbackHistory)
from app.reporting import get_report_db
from app.source_status import source_panel


FIRST, SECOND = "zhelezoglo", "darashina"
AUTH = {"x-wb-bridge-secret": "local-test-secret"}
PATH = "/api/internal-wb/heartbeat"


@pytest.fixture
def local(tmp_path, monkeypatch):
    database = tmp_path / "bridge.db"
    url = f"sqlite:///{database}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    settings = Settings(_env_file=None, database_url=url, app_mode="live", enable_internal_wb_capture=True,
                        active_accounts=f"{FIRST},{SECOND}", wb_internal_bridge_secret=AUTH["x-wb-bridge-secret"],
                        wb_token_zhelezoglo="offline-first", wb_token_darashina="offline-second",
                        backup_enabled=False, backup_directory=str(tmp_path / "copies"))
    with factory.begin() as db:
        db.add_all([Account(id=k, name=k, token_env="TEST") for k in (FIRST, SECOND)])
    with factory() as db:
        pair(db, FIRST, "sid-first")

    def database_session():
        with factory() as db:
            yield db

    for dependency in (main.get_db, get_report_db):
        monkeypatch.setitem(main.app.dependency_overrides, dependency, database_session)
    monkeypatch.setattr(main, "auth_session_factory", factory)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(infrastructure, "get_settings", lambda: settings)
    client = TestClient(main.app, base_url="http://127.0.0.1:8810")
    try:
        yield client, factory, settings, database
    finally:
        client.close()
        engine.dispose()


def signal(session_id, sequence=0, **changes):
    return {"account_id": FIRST, "supplier_id": "sid-first", "session_id": str(session_id),
            "sequence": sequence, **changes}


def f12(view, account_id=FIRST):
    account = next(row for row in view["accounts"] if row["id"] == account_id)
    return next(row for row in account["sources"] if row["id"] == "adspower_f12")


def test_bridge_auth_pairing_legacy_observations_and_schema_upgrade(local, monkeypatch, sign_in_pilot):
    client, factory, settings, _ = local
    body = signal(uuid4())
    with factory() as db:
        old = datetime.now(timezone.utc) - timedelta(days=30)
        db.add(InternalWbObservation(event_id="event", event_hash="hash", account_id=FIRST, supplier_id="sid-first",
                                     source_key="test", host="seller.example", path="/record", method="GET", observed_at=old))
        db.commit()
        engine = db.get_bind()
    # Existing databases have a confirmed binding and observations before the lease table exists.
    InternalWbBridgeSession.__table__.drop(engine)
    migrate_sqlite_schema(engine)
    migrate_sqlite_schema(engine)
    assert client.get("/api/source-status").status_code == 401
    sign_in_pilot(client, factory)
    employee_view = client.get("/api/source-status").json()
    assert all(row["id"] != "adspower_f12" for account in employee_view["accounts"] for row in account["sources"])
    sign_in_pilot(client, factory, role="manager")
    view = client.get("/api/source-status").json()
    assert f12(view)["heartbeat_status"] == "not_received"
    assert f12(view)["last_heartbeat_at"] is None and f12(view)["last_data_at"] == old.isoformat()
    assert f12(view, SECOND)["heartbeat_status"] == "unbound"
    assert client.post(PATH, json=body).status_code == 401
    assert client.post(PATH, json=body, headers={**AUTH, "Origin": "https://wrong.invalid"}).status_code == 403
    assert client.post(PATH, json={**body, "supplier_id": "other"}, headers=AUTH).status_code == 403
    assert client.post(PATH, json={**body, "account_id": SECOND}, headers=AUTH).status_code == 403
    assert client.post(PATH, json={**body, "observed_at": old.isoformat()}, headers=AUTH).status_code == 422
    assert client.post(PATH, json={**body, "sequence": 1}, headers=AUTH).status_code == 409
    monkeypatch.setattr(settings, "active_accounts", SECOND)
    assert client.post(PATH, json=body, headers=AUTH).status_code == 403
    monkeypatch.setattr(settings, "enable_internal_wb_capture", False)
    assert client.post(PATH, json=body, headers=AUTH).status_code == 404
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(InternalWbBridgeSession)) == 0
        assert db.scalar(select(func.count()).select_from(InternalWbObservation)) == 1


def test_multiple_attachments_late_updates_and_detach(local, monkeypatch):
    client, factory, settings, _ = local
    start = datetime.now(timezone.utc)
    now = start
    monkeypatch.setattr(heart, "utcnow", lambda: now)
    a, b = uuid4(), uuid4()

    def send(session, seq, **data):
        response = client.post(PATH, json=signal(session, seq, **data), headers=AUTH)
        assert response.status_code == 200
        return response.json()["accepted"]

    def view():
        with factory() as db:
            return f12(source_panel(db, settings, manager=False, now=now))

    assert send(a, 0)
    now += timedelta(seconds=20)
    assert send(b, 0) and send(a, 2)
    now += timedelta(seconds=10)
    assert not send(a, 1, state="detached") and not send(a, 0)
    assert view()["last_heartbeat_at"] == (start + timedelta(seconds=20)).isoformat()
    assert send(a, 3, state="detached") and not send(a, 3, state="detached")
    assert client.post(PATH, json=signal(a, 4), headers=AUTH).status_code == 409
    assert view()["heartbeat_status"] == "online"
    # This still-live tab renews its own session after the other tab exited.
    assert send(b, 1)
    now += timedelta(seconds=120)
    assert view()["heartbeat_status"] == "online"
    now += timedelta(seconds=1)
    assert view()["heartbeat_status"] == "stale"
    assert client.post(PATH, json=signal(b, 2), headers=AUTH).status_code == 409
    assert view()["heartbeat_stale_at"] == (now - timedelta(seconds=1)).isoformat()
    c = uuid4()
    assert send(c, 0) and send(c, 1, state="detached")
    now += timedelta(hours=5)
    assert view()["heartbeat_status"] == "detached"
    assert view()["last_data_at"] is None and view()["last_success_at"] is None


def test_simultaneous_signals_never_move_sequence_back(local):
    _, factory, settings, _ = local
    session_id = uuid4()

    def record(seq):
        with factory() as db:
            return heart.record_heartbeat(db, heart.Heartbeat(**signal(session_id, seq)), settings.active_account_ids)

    with ThreadPoolExecutor(max_workers=5) as pool:
        assert sum(pool.map(record, [0] * 5)) == 1
        list(pool.map(record, [2, 1, 4, 3, 5]))
    with factory() as db:
        assert db.scalars(select(InternalWbBridgeSession)).one().sequence == 5


def test_capture_kinds_count_only_stored_unique_observations_in_each_account(local, monkeypatch, sign_in_pilot):
    client, factory, _, _ = local
    old = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=1)
    keys = ["questions_internal", "return_index", "return_internal", "return_archive_index", "return_archive_internal",
            "order_internal", "order_feed_internal", "discovery", "PRIVATE-UNKNOWN-1", "PRIVATE-UNKNOWN-2"]
    with factory.begin() as db:
        for i, key in enumerate(keys):
            db.add(InternalWbObservation(event_id=str(i), event_hash=str(i), account_id=FIRST, supplier_id="sid-first",
                                         source_key=key, host="private.invalid", path="/private", method="GET",
                                         observed_at=old.replace(tzinfo=None) + timedelta(seconds=i)))
        db.add(InternalWbObservation(event_id="other", event_hash="other", account_id=SECOND, supplier_id="sid-second",
                                     source_key="feedback_internal", host="private.invalid", path="/private", method="GET",
                                     observed_at=old + timedelta(days=4)))
        db.add(SellerFeedbackHistory(account_id=FIRST, nm_id="sku", observed_day=old.date().isoformat(),
                                     observed_at=old + timedelta(days=5), total_count=10, counted_count=9))
    newest = old + timedelta(minutes=10)
    event = {"account_id": FIRST, "supplier_id": "sid-first", "event_id": "one-page", "source_key": "feedback_internal",
             "observed_at": newest.astimezone(timezone(timedelta(hours=3))).isoformat(),
             "request": {"method": "GET", "host": "seller-reviews.wildberries.ru",
                         "path": "/ns/fa-seller-api/reviews-ext-seller-portal/api/v3/feedbacks"}, "response": {}}
    sign_in_pilot(client, factory, "manager")
    paths = ("/api/source-status", "/api/infrastructure/status")
    for path in paths:
        assert f12(client.get(path).json())["last_ingest_at"] is None
    received = newest + timedelta(hours=1)
    monkeypatch.setattr(internal_bridge, "utcnow", lambda: received)
    first = client.post("/api/internal-wb/ingest", json=event, headers=AUTH)
    assert first.status_code == 200 and first.json()["created"] is True
    for path in paths:
        row = f12(client.get(path).json())
        assert datetime.fromisoformat(row["last_ingest_at"]) == received
        assert datetime.fromisoformat(row["last_data_at"]) == newest and row["last_result_count"] == 11
    received += timedelta(seconds=30)
    repeat = client.post("/api/internal-wb/ingest", json=event, headers=AUTH)
    assert repeat.status_code == 200 and repeat.json()["created"] is False
    for path in paths:
        response = client.get(path)
        assert response.status_code == 200
        view = response.json()
        row = f12(view)
        kinds = row["capture_kinds"]
        counts = {kind["kind"]: kind["count"] for kind in kinds}
        assert counts == {"questions": 1, "reviews": 1, "returns": 2, "return_archive": 2, "orders": 2,
                          "discovery": 1, "other": 2}
        assert len(kinds) == len(counts) and row["last_result_count"] == sum(counts.values()) == 11
        assert datetime.fromisoformat(row["last_data_at"]) == newest
        assert datetime.fromisoformat(row["last_ingest_at"]) == received
        by_kind = {item["kind"]: datetime.fromisoformat(item["last_data_at"]) for item in kinds}
        assert by_kind["reviews"] == newest and by_kind["other"] == old + timedelta(seconds=9)
        assert row["heartbeat_status"] == "not_received" and f12(view, SECOND)["last_result_count"] == 1
        assert "PRIVATE-UNKNOWN" not in repr(kinds) and "private.invalid" not in repr(kinds)

    observed_again = {**event, "event_id": "next-open", "observed_at": received.isoformat()}
    assert client.post("/api/internal-wb/ingest", json=observed_again, headers=AUTH).json()["created"] is False
    for path in paths:
        row = f12(client.get(path).json())
        assert datetime.fromisoformat(row["last_data_at"]) == newest and row["last_result_count"] == 11


def test_monitor_distinguishes_binding_stale_and_reconnected_sessions(local, monkeypatch, sign_in_pilot):
    client, factory, settings, _ = local
    sign_in_pilot(client, factory, "manager")

    def monitor():
        for _ in range(2):
            infrastructure.inspect_and_record(factory, settings)
        status = client.get("/api/infrastructure/status")
        assert status.status_code == 200
        return status.json()

    initial = monitor()
    assert f12(initial)["issue_code"] is None and f12(initial, SECOND)["issue_code"] == "capture_binding"
    with factory() as db:
        pair(db, SECOND, "sid-second")
    assert f12(monitor(), SECOND)["heartbeat_status"] == "not_received"
    assert client.get("/api/infrastructure/notice").json()["active_count"] == 0
    actual = datetime.now(timezone.utc) - timedelta(seconds=1)
    now = actual - timedelta(minutes=10)
    monkeypatch.setattr(heart, "utcnow", lambda: now)
    assert client.post(PATH, json=signal(uuid4()), headers=AUTH).json()["accepted"]
    stale = monitor()
    row = f12(stale)
    assert row["issue_code"] == "capture_heartbeat_stale"
    assert datetime.fromisoformat(row["last_failure_at"]) == now + heart.TIMEOUT
    old_key = client.get("/api/infrastructure/notice").json()["latest_key"]
    # A new attachment arrives and expires entirely between two monitor passes.
    now = actual - timedelta(minutes=5)
    assert client.post(PATH, json=signal(uuid4()), headers=AUTH).json()["accepted"]
    second_outage = monitor()
    incidents = [n for n in second_outage["notifications"] if n["account_id"] == FIRST]
    assert len(incidents) == 2
    assert incidents[0]["status"] == "active" and incidents[0]["key"] != old_key
    assert incidents[1]["status"] == "resolved" and incidents[1]["key"] == old_key
    assert datetime.fromisoformat(incidents[1]["resolved_at"]) == now
    now = actual
    assert client.post(PATH, json=signal(uuid4()), headers=AUTH).json()["accepted"]
    recovered = monitor()
    assert f12(recovered)["heartbeat_status"] == "online" and f12(recovered)["issue_code"] is None
    assert all(n["status"] == "resolved" for n in recovered["notifications"])
    assert client.get("/api/infrastructure/notice").json()["active_count"] == 0


def test_restore_invalidates_lease_and_keeps_confirmed_binding(local, tmp_path, monkeypatch):
    client, factory, settings, database = local
    session = uuid4()
    now = datetime.now(timezone.utc) - timedelta(minutes=5)
    monkeypatch.setattr(heart, "utcnow", lambda: now)
    with factory() as db:
        pair(db, SECOND, "sid-second")
    assert client.post(PATH, json=signal(uuid4(), account_id=SECOND, supplier_id="sid-second"), headers=AUTH).json()["accepted"]
    now += timedelta(minutes=5)
    assert client.post(PATH, json=signal(session), headers=AUTH).json()["accepted"]
    infrastructure.inspect_and_record(factory, settings)
    with factory() as db:
        assert f12(source_panel(db, settings, manager=False))["heartbeat_status"] == "online"
        assert db.scalars(select(InfrastructureIncident)).one().open_key == heart.heartbeat_condition(SECOND)
    space = {"reserve_mib": 0, "margin_mib": 0}
    snapshot = local_backup.create_backup(database, directory=tmp_path / "snapshots", **space)
    restored = tmp_path / "restored.db"
    local_backup.restore_database(snapshot, restored, confirm_stopped=True, **space)
    engine = create_engine(f"sqlite:///{restored}")
    try:
        sessions = sessionmaker(bind=engine)
        with sessions() as db:
            assert set(db.scalars(select(InternalWbAccountBinding.supplier_id))) == {"sid-first", "sid-second"}
            row = f12(source_panel(db, settings, manager=False))
            assert row["heartbeat_status"] == "not_received" and row["last_heartbeat_at"] is None
            archived = db.scalars(select(InfrastructureIncident)).one()
            assert archived.open_key is None and archived.issue_code == "capture_heartbeat_restore"
            for sequence in (0, 1):
                with pytest.raises(heart.ReconnectRequired):
                    heart.record_heartbeat(db, heart.Heartbeat(**signal(session, sequence)), settings.active_account_ids)
                db.rollback()
            assert heart.record_heartbeat(db, heart.Heartbeat(**signal(uuid4())), settings.active_account_ids)
            assert f12(source_panel(db, settings, manager=False))["heartbeat_status"] == "online"
    finally:
        engine.dispose()
