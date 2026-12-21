"""REP-03 through normal sync and report routes with a local database and a fake WB client."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import reporting, services
from app.activity_journal import activity
from app.config import Settings
from app.database import Base, migrate_sqlite_schema
from read_cabinet_fixture import bind_fixture, fixture_token_for
from app.models import Account, Chat, ManagerReport, ManagerReportRevision, Message, User
from app.staff_analytics import staff_metrics
from app.user_auth import Principal
from app.access_control import PRESETS
from app.wb_client import EventPage


A, B = "zhelezoglo", "darashina"
T = datetime(2026, 1, 15, 11, tzinfo=timezone.utc)


@pytest.fixture
def crm(tmp_path, monkeypatch, two_synthetic_accounts):
    engine = create_engine("sqlite:///" + (tmp_path / "crm.db").as_posix(), connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    users = [Principal(i, f"user{i}", f"Сотрудник {i}", role, permissions=PRESETS[role])
             for i, role in [(1, "employee"), (2, "manager"), (3, "employee")]]
    with sessions.begin() as db:
        db.add_all([Account(id=key, name=key, token_env="TEST") for key in (A, B)])
        for key in (A, B):
            bind_fixture(db, key)
        db.add_all([User(id=u.id, login=u.login, display_name=u.display_name, role=u.role,
                         password_salt="-", password_hash="-") for u in users])
        db.flush()
        db.add_all([Chat(id=i, account_id=key, wb_chat_id=wid) for i, key, wid in (
            (1, A, "shared-chat"), (2, B, "shared-chat"), (3, A, "without-report"), (4, A, "draft"))])
    api = FastAPI()
    api.include_router(reporting.router)

    def test_db():
        with sessions() as db:
            yield db

    @api.middleware("http")
    async def test_principal(request: Request, call_next):
        request.state.auth_user = users[int(request.headers.get("x-test-user", "1")) - 1]
        return await call_next(request)

    api.dependency_overrides[reporting.get_report_db] = test_db
    client = TestClient(api)
    batch = []
    class Source:
        def __init__(self, *args): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def list_chats(self): return []
        async def get_events(self, cursor):
            if getattr(self, "served", False):
                return EventPage([], cursor)
            self.served = True
            return EventPage(batch, str(int(cursor or 0) + 1))
    monkeypatch.setattr(services, "WBChatClient", Source)
    config = Settings(_env_file=None, app_mode="live", wb_token_zhelezoglo=fixture_token_for(A), wb_token_darashina=fixture_token_for(B))

    def sync(account, *events):
        batch[:] = events
        with sessions() as db:
            result = asyncio.run(services.sync_account(db, config, account))
            assert result["status"] == "connected", result

    try:
        yield client, sessions, sync
    finally:
        client.close()
        engine.dispose()


def event(identifier, second, **extra):
    return {"chatID": "shared-chat", "eventID": identifier, "sender": "client", "eventType": "message",
            "source": "rusite", "message": {"text": "Синтетическое сообщение"}, "addTimestamp": (T + timedelta(seconds=second)).isoformat(), **extra}


@pytest.mark.parametrize("extra, expected", [
    ({"source": "android"}, True), ({"source": "ios"}, True),
    ({"source": "rusite"}, True),
    ({"source": "seller-portal", "sender": "seller"}, False),
    ({"source": "seller-public-api", "sender": "seller"}, False),
    ({"source": "seller"}, False), ({"senderType": "seller"}, False),
    ({"sender": None, "source": "rusite"}, False),
    ({"sender": None, "source": "buyer"}, False),
    ({"source": "unknown"}, False),
])
def test_platform_source_never_replaces_explicit_author(extra, expected):
    assert services._confirmed_buyer_message(event("check", 1, **extra), "shared-chat") is expected


def test_repeat_preserves_history_exact_scope_idempotency_and_conflicting_tabs(crm, monkeypatch):
    http, sessions, sync = crm
    clock = [T]
    monkeypatch.setattr(reporting, "utcnow", lambda: clock[0])
    def create(chat, account):
        result = http.post(f"/api/chats/{chat}/reports", json={"account_id": account})
        assert result.status_code == 201
        return f"/api/reports/{result.json()['id']}"
    def get(path, account=A):
        return http.get(path, params={"account_id": account}).json()
    path = create(1, A)
    other = create(2, B)
    draft = create(4, A)
    operation = {"account_id": A, "operation_date": "2026-01-01", "operation_type": "replacement",
                 "purpose": "Пример", "client_key": "test-key-01", "amount_kopecks": 1500}
    assert http.post(path + "/operations", json=operation).status_code == 201
    for target, account in ((path, A), (other, B)):
        assert http.patch(target, json={"account_id": account, "status": "complete", "comment": "Обработано",
                                        "negative_result": "supplemented", "report_date": "2026-01-01"}).status_code == 200
    before = get(path)
    sync(A, event("old", -1), event("boundary", 0), event("seller", 1, sender="seller"),
         event("system", 2, sender="system"), event("unknown", 2, sender=None),
         event("bad-time", 2, addTimestamp="invalid"), event("service", 2, eventType="other"),
         event("no-clock", 2, addTimestamp="2026-01-16"), event("future", 2, addTimestamp="2099-12-01T00:00:00Z"),
         event("no-id", 2, eventID=None), event("summary", 2, message={}),
         event("no-report", 2, chatID="without-report"), event("initial", 2, chatID="draft"))
    assert get(path) == before
    assert not get(draft)["follow_up"]["pending"]
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(ManagerReport)) == 3

    first = event("one", 4, message={"attachments": {"images": [{"id": "test-image"}]}})
    sync(A, first, event("out-of-order", 3), first)
    current = get(path)
    follow = current.pop("follow_up")
    assert current == {k: v for k, v in before.items() if k != "follow_up"}
    assert follow["pending"] and follow["received_at"] == (T + timedelta(seconds=4)).isoformat()
    assert get(other, B)["follow_up"]["message_id"] is None
    sync(A, first)
    assert get(path)["follow_up"] == follow
    assert http.patch(path, json={"account_id": A, "status": "complete"}).json()["follow_up"] == follow
    sync(A, event("two", 5, addTimestamp=str(int((T + timedelta(seconds=5)).timestamp() * 1000))))
    latest = get(path)["follow_up"]
    url = path + "/follow-up/complete"
    body = {"account_id": A, "expected_message_id": latest["message_id"]}
    assert http.post(url, json={**body, "account_id": B}).status_code == 404
    assert http.post(url, json=body, headers={"x-test-user": "3"}).status_code == 403
    assert http.post(url, json={**body, "expected_message_id": follow["message_id"]}).status_code == 409
    assert get(path)["follow_up"] == latest
    clock[0] = T + timedelta(seconds=10)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: http.post(url, json=body, headers={"x-test-user": "2"}), range(2)))
    assert all(r.status_code == 200 and not r.json()["follow_up"]["pending"] for r in results)
    assert all(r.json()["operations"] == before["operations"] for r in results)
    sync(A, event("late", 9), first)
    assert not get(path)["follow_up"]["pending"]
    sync(B, first)
    assert get(other, B)["follow_up"]["pending"]
    sync(A, event("third", 11))
    assert get(path)["follow_up"]["pending"] and http.post(url, json=body).status_code == 409
    with sessions() as db:
        records = db.scalars(select(ManagerReportRevision).where(ManagerReportRevision.report_id == before["id"])).all()
        history = [r for r in records if r.event.startswith("report_follow_up_")]
        assert [r.event for r in history] == ["report_follow_up_opened", "report_follow_up_updated",
                                               "report_follow_up_completed", "report_follow_up_opened"]
        assert [r.actor_user_id for r in history] == [None, None, 2, None]
        stats = staff_metrics(db, [A], kind="chat")
        assert stats["total_items"] == 1 and stats["items"][0]["employee_id"] == 2
        log = activity(db, Principal(2, "manager", "Руководитель", "manager", permissions=PRESETS["manager"]), account_id=A, module="reports")
        observed = [(item["action"], item["actor_kind"], item["actor_id"]) for item in log["items"]]
        assert ("Начата повторная обработка обращения", "system", None) in observed
        assert ("Поступило следующее сообщение покупателя", "system", None) in observed
        assert observed.count(("Завершена повторная обработка обращения", "employee", 2)) == 1


def test_legacy_proven_completion_precedes_later_edit_and_migration_is_repeatable(crm):
    _, sessions, sync = crm
    with sessions.begin() as db:
        r = ManagerReport(account_id=A, chat_id=1, status="complete", updated_at=T+timedelta(days=2))
        db.add(r)
        db.flush()
        db.add(ManagerReportRevision(account_id=A, report_id=r.id, event="report_edited", created_at=T,
                changes_json='{"status":{"before":"draft","after":"complete"}}'))
        db.add(ManagerReport(account_id=B, chat_id=2, status="complete", updated_at=T+timedelta(days=2)))
    sync(A, event("known-after-closure", 60))
    sync(B, event("uncertain", 60))
    with sessions() as db:
        reports = list(db.scalars(select(ManagerReport).order_by(ManagerReport.id)))
        assert [r.follow_up_pending for r in reports] == [True, False]
        engine = db.get_bind()
    # Modelled after an old (pre-REP-03) schema, on the temporary fixture only.
    with engine.begin() as connection:
        for column in ("follow_up_pending", "follow_up_message_id", "follow_up_received_at", "follow_up_handled_at"):
            connection.exec_driver_sql(f"ALTER TABLE manager_reports DROP COLUMN {column}")
    migrate_sqlite_schema(engine)
    migrate_sqlite_schema(engine)
    with sessions() as db:
        assert all(not r.follow_up_pending and r.follow_up_message_id is None for r in db.scalars(select(ManagerReport)))


def test_failed_ingest_rolls_back_both_message_and_follow_up_then_retries(crm, monkeypatch):
    _, sessions, sync = crm
    with sessions.begin() as db:
        db.add(ManagerReport(account_id=A, chat_id=1, status="complete", follow_up_handled_at=T))

    def fail(_db, _chat):
        raise RuntimeError("synthetic transaction failure")

    with monkeypatch.context() as changes:
        changes.setattr(services, "cache_order_from_chat", fail)
        with pytest.raises(RuntimeError, match="synthetic transaction failure"):
            sync(A, event("once", 1))
    with sessions() as db:
        assert not db.scalar(select(ManagerReport)).follow_up_pending
        assert db.scalar(select(func.count()).select_from(Message)) == 0
        assert db.scalar(select(func.count()).select_from(ManagerReportRevision)) == 0
    sync(A, event("once", 1))
    sync(A, event("once", 1))
    with sessions() as db:
        assert db.scalar(select(ManagerReport)).follow_up_pending
        assert db.scalar(select(func.count()).select_from(Message)) == 1
        assert db.scalar(select(func.count()).select_from(ManagerReportRevision)) == 1
