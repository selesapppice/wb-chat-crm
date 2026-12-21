import asyncio
import json
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app import main, staff_analytics
from app.database import Base
from read_cabinet_fixture import bind_fixture, fixture_token_for
from app.models import (Account, CabinetWritePermission, Chat, ChatReadCoverageStart, ChatUnreadInterval, ManagerReport,
                        ManagerReportRevision, Message, ReplyActionLog, ReviewRatingAssessment, ReviewSnapshot, User)
from app.staff_analytics import staff_metrics


AT = datetime(2026, 12, 4, 20, 59, tzinfo=timezone.utc)
NEXT = AT + timedelta(minutes=2)


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        for i, a in enumerate(("zhelezoglo", "darashina"), 1):
            session.add(Account(id=a, name=a, token_env="TEST"))
            session.add(User(id=i, login=f"user{i}", display_name=f"Работник {i}", role="employee",
                             password_hash="-", password_salt="-"))
            session.add(Chat(id=i, account_id=a, wb_chat_id="same", is_demo=False))
        session.commit()
        yield session
    engine.dispose()


def message(db, number, chat=1, actor=1, at=AT, status="sent", event=None):
    account = "zhelezoglo" if chat == 1 else "darashina"
    db.add(Message(account_id=account, chat_id=chat, sender="seller", actor_user_id=actor, occurred_at=at,
                   delivery_status=status, wb_event_id=event or f"local-{account}-{chat}-{number}"))


def audit(db, kind, source, status, actor=2, at=NEXT):
    db.add(ReplyActionLog(account_id="zhelezoglo", kind=kind, source_id=source, status=status,
                          actor_user_id=actor, updated_at=at, text_sha256="hash"))


def test_outcomes_are_unique_then_attributed_and_periods_use_moscow_event_time(db):
    accounts = ["zhelezoglo","darashina"]
    message(db, 1)
    message(db, 2, actor=2, at=NEXT)
    message(db, 3, chat=2, actor=None, at=NEXT)
    message(db, 4, status="simulated", actor=1)
    message(db, 5, event="ingested-externally", status="received")
    audit(db, "question", "same", "verified")
    audit(db, "review", "same", "verified")
    audit(db, "review", "unknown", "indeterminate")
    audit(db, "question", "unknown", "accepted_unverified")
    db.commit()
    all_data = staff_metrics(db, accounts)
    assert all_data["totals"] == {"total":4, "chat":2, "review":1, "question":1, "covered_negative":0,
                                  "chat_participations":1, "chat_completions":0}
    assert [r["employee_id"] for r in all_data["employees"]] == [1, 2, None]
    assert all(i["href"].startswith(("/?", "/workspace?")) for i in all_data["items"])
    assert staff_metrics(db, accounts, employee_id=1)["total_items"] == 0
    assert staff_metrics(db, accounts, employee_id=0)["total_items"] == 1
    old = staff_metrics(db, accounts, date(2026,12,4), date(2026,12,4))
    assert old["total_items"] == 1 and old["items"][0]["employee_id"] == 1
    night = staff_metrics(db, accounts, shift_from=AT, shift_to=NEXT)
    assert night["total_items"] == 1
    assert staff_metrics(db, accounts, kind="review", page_size=1)["total_items"] == 1


def test_completed_report_uses_revision_and_exact_review_at_event_time(db):
    report = ManagerReport(account_id="zhelezoglo", chat_id=1, status="draft", employee_name="Имя из поля",
                           review_feedback_id="later-changed", negative_result="unresolved")
    review = ReviewSnapshot(account_id="zhelezoglo", feedback_id="exact", rating=2)
    db.add_all([report,review])
    db.flush()
    db.add(ReviewRatingAssessment(review_id=review.id, negative_at=AT-timedelta(days=1), negative_rating=2,
                                  last_observed_at=AT, last_rating=2))
    def rev(event, at, actor, **fields):
        changes = {name: {"after": value} for name,value in fields.items()}
        db.add(ManagerReportRevision(account_id="zhelezoglo",report_id=report.id,event=event,
                                     changes_json=json.dumps(changes), actor_user_id=actor, created_at=at))
    rev("report_created", AT-timedelta(hours=2), 1, status="draft", review_feedback_id="exact")
    rev("report_edited", AT, 2, status="complete", negative_result="rating_raised")
    rev("report_edited", NEXT, 1, negative_result="temporarily_hidden")
    rev("legacy_baseline", NEXT+timedelta(days=1), None, status="complete", negative_result="deleted")
    db.commit()
    early = staff_metrics(db, ["zhelezoglo"], date(2026,12,4), date(2026,12,4))
    assert early["totals"]["total"] == 2 and early["totals"]["covered_negative"] == 1
    assert {i["employee_id"] for i in early["items"]} == {2}
    latest = staff_metrics(db, ["zhelezoglo"])
    assert latest["totals"]["covered_negative"] == 0
    assert latest["total_items"] == 2 and latest["employees"][0]["employee_id"] == 1


def test_standalone_legacy_baseline_and_unlinked_wb_replies_do_not_manufacture_activity(db):
    report = ManagerReport(account_id="zhelezoglo", chat_id=1, status="complete", employee_name="Подменено")
    db.add(report)
    db.flush()
    db.add(ManagerReportRevision(account_id="zhelezoglo",report_id=report.id,event="legacy_baseline",actor_name="Агент",
                                changes_json='{"status":{"after":"complete"}}',created_at=AT))
    db.commit()
    assert staff_metrics(db, ["zhelezoglo"])["totals"]["total"] == 0


def test_read_intervals_measure_only_documented_queue_and_credit_each_reader(db, monkeypatch):
    earlier = AT - timedelta(days=3)
    db.add_all([ChatReadCoverageStart(account_id=a, started_at=earlier) for a in ["zhelezoglo", "darashina"]])
    db.add_all([
        ChatUnreadInterval(account_id="zhelezoglo", chat_id=1, opened_at=earlier, closed_at=AT, reader_user_id=1),
        ChatUnreadInterval(account_id="zhelezoglo", chat_id=1, opened_at=AT+timedelta(seconds=1), closed_at=NEXT, reader_user_id=2),
        ChatUnreadInterval(account_id="darashina", chat_id=2, opened_at=AT),
    ])
    db.get(Chat, 2).unread = 4
    db.commit()
    monkeypatch.setattr(staff_analytics, "utcnow", lambda: NEXT+timedelta(days=2))
    data = staff_metrics(db, ["zhelezoglo","darashina"], date(2026,12,4), date(2026,12,5))
    assert data["totals"]["total"] == 0
    assert data["coverage"]["unread_chats"] == 2 and data["coverage"]["read_chats"] == 1
    assert data["coverage"]["percent"] == 50 and data["coverage"]["current_unread_chats"] == 1
    assert {r["employee_id"]: r["read_chats"] for r in data["employees"]} == {1: 1, 2: 1}
    team = staff_metrics(db, ["zhelezoglo", "darashina"], date(2026,12,4), date(2026,12,5), measure="read")
    assert team["total_items"] == 1 and team["items"][0]["employee_ids"] == [1, 2]
    first = staff_metrics(db, ["zhelezoglo", "darashina"], date(2026,12,4), date(2026,12,5),
                          employee_id=1, measure="read")
    assert first["coverage"]["percent"] == 50 and first["items"][0]["read_at"] == AT.isoformat()
    assert first["items"][0]["employee_ids"] == [1]
    reads = staff_metrics(db, ["zhelezoglo","darashina"], date(2026,12,4), date(2026,12,5),
                          employee_id=2, measure="read")
    assert reads["total_items"] == 1 and reads["items"][0]["employee_id"] == 2
    queue = staff_metrics(db, ["zhelezoglo","darashina"], date(2026,12,4), date(2026,12,5),
                          employee_id=2, measure="unread", page_size=1, page=2)
    assert queue["total_items"] == 2 and len(queue["items"]) == 1
    old = staff_metrics(db, ["zhelezoglo"], date(2026,11,1), date(2026,12,4))
    assert old["coverage"]["percent"] is None and not old["coverage"]["complete"]
    assert staff_metrics(db, ["darashina"], kind="question")["coverage"]["percent"] is None


def test_manual_send_and_read_capture_authenticated_employee_only_on_success(db, monkeypatch):
    from app.config import Settings
    from app.user_auth import Principal
    from starlette.requests import Request
    req = Request({"type":"http","headers":[]})
    req.state.auth_user = Principal(1,"user1","Работник 1","employee")
    class Client:
        error = False
        def __init__(self,*args): pass
        async def __aenter__(self): return self
        async def __aexit__(self,*args): pass
        async def refresh_reply_sign(self,*args): return "local-fake"
        async def send_message(self,*args): return {"error":self.error}
    monkeypatch.setattr(main, "WBChatClient", Client)
    monkeypatch.setattr(main, "settings", Settings(_env_file=None,app_mode="live",allow_send_messages=True,
                                                  wb_token_zhelezoglo="fake"))
    db.get(Chat, 1).unread = 2
    db.commit()
    main.mark_read(1, req, db)
    main.mark_read(1, req, db)
    assert db.query(ChatUnreadInterval).one().reader_user_id == 1
    assert staff_metrics(db, ["zhelezoglo"])["total_items"] == 0
    from uuid import uuid4
    identity = {"account_id": "zhelezoglo", "wb_chat_id": "same"}
    asyncio.run(main.send_message(1, main.SendMessageBody(text="Тест", request_id=uuid4(), **identity),req,db))
    Client.error = True
    with pytest.raises(main.HTTPException):
        asyncio.run(main.send_message(1, main.SendMessageBody(text="Тест", request_id=uuid4(), **identity),req,db))
    assert db.scalars(select(Message)).one().actor_user_id == 1
    assert staff_metrics(db, ["zhelezoglo"])["total_items"] == 1


def test_server_chat_permission_is_rechecked_before_wb_send(db, monkeypatch):
    from uuid import uuid4
    from app.config import Settings
    from app.user_auth import Principal
    from starlette.requests import Request
    req = Request({"type": "http", "headers": []})
    req.state.auth_user = Principal(1, "user1", "Работник", "employee")
    calls = []
    revoke_during_read = True

    class Client:
        def __init__(self, *args): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def refresh_reply_sign(self, *args):
            calls.append("read")
            if revoke_during_read:
                db.get(CabinetWritePermission, ("zhelezoglo", "chat")).enabled = False
                db.commit()
            return "sign"
        async def send_message(self, *args):
            calls.append("send")
            return {}

    settings = Settings(_env_file=None, app_mode="live", allow_send_messages=True,
                        public_origin="https://crm.example.test", wb_token_zhelezoglo="fake")
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "WBChatClient", Client)
    body = main.SendMessageBody(text="Тест", account_id="zhelezoglo", wb_chat_id="same", request_id=uuid4())
    with pytest.raises(main.HTTPException) as blocked:
        asyncio.run(main.send_message(1, body, req, db))
    assert blocked.value.status_code == 403 and calls == []
    db.add(CabinetWritePermission(account_id="zhelezoglo", kind="chat", enabled=True))
    db.commit()
    with pytest.raises(main.HTTPException) as revoked:
        asyncio.run(main.send_message(1, body, req, db))
    assert revoked.value.status_code == 403 and calls == ["read"]
    assert db.query(Message).count() == 0
    db.rollback()
    db.get(CabinetWritePermission, ("zhelezoglo", "chat")).enabled = True
    db.commit()
    revoke_during_read = False
    assert asyncio.run(main.send_message(1, body, req, db))["simulated"] is False
    assert calls == ["read", "read", "send"]


def test_staff_http_route_uses_exact_shift_and_checks_accounts(tmp_path, monkeypatch):
    from app.config import Settings
    from app.reporting import get_report_db
    from app.user_auth import AUTH_COOKIE, issue_session
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker

    engine = create_engine(f"sqlite:///{tmp_path / 'staff.sqlite'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as s:
        s.add(Account(id="darashina", name="Test", token_env="TEST"))
        user = User(id=3, login="staff-fixture", display_name="Staff fixture", role="manager",
                    password_hash="unused", password_salt="unused")
        s.add(user)
        s.add(Chat(id=2, account_id="darashina", wb_chat_id="example", is_demo=False))
        message(s, 1, chat=2, actor=None, at=AT)
        s.flush()
        auth_token = issue_session(s, user)
    def get_db():
        with sessions() as s:
            yield s
    monkeypatch.setattr(main, "auth_session_factory", sessions)
    monkeypatch.setattr(staff_analytics, "get_settings", lambda: Settings(_env_file=None, active_accounts="darashina"))
    main.app.dependency_overrides[get_report_db] = get_db
    try:
        client = TestClient(main.app)
        client.cookies.set(AUTH_COOKIE, auth_token)
        url = "/api/workspace/analytics/staff"
        params = dict(account_id="darashina", period="shift", shift_from="2026-12-04T22:00", shift_to="2026-12-05T05:00")
        assert client.get(url, params=params).json()["totals"]["chat"] == 1
        assert client.get(url, params={**params, "account_id":"zhelezoglo"}).status_code == 404
        assert client.get(url, params={**params, "shift_to":"2026-12-04T10:00"}).status_code == 422
    finally:
        main.app.dependency_overrides.pop(get_report_db, None)
        engine.dispose()

def test_later_unresolved_result_revokes_coverage_but_preserves_work(db):
    review = ReviewSnapshot(account_id="zhelezoglo", feedback_id="one", rating=1)
    db.add(review)
    db.add(Chat(id=3, account_id="zhelezoglo", wb_chat_id="second", is_demo=False))
    db.flush()
    db.add(ReviewRatingAssessment(review_id=review.id, negative_at=AT-timedelta(days=1), negative_rating=1,
                                  last_observed_at=AT, last_rating=1))
    for chat_id, actor, at, result in [(1, 1, AT, "deleted"), (3, 2, NEXT, "unresolved")]:
        report = ManagerReport(account_id="zhelezoglo", chat_id=chat_id)
        db.add(report)
        db.flush()
        db.add(ManagerReportRevision(account_id="zhelezoglo", report_id=report.id,event="report_edited", actor_user_id=actor,
                                     created_at=at, changes_json=json.dumps({"status":{"after":"complete"},
                                     "review_feedback_id":{"after":"one"}, "negative_result":{"after":result}})))
    db.commit()
    data = staff_metrics(db, ["zhelezoglo"])
    assert data["totals"]["chat"] == 2 and data["totals"]["review"] == 1
    assert data["totals"]["covered_negative"] == 0
    assert {e["employee_id"]: e["covered_negative"] for e in data["employees"]} == {1:0, 2:0}

def test_ingested_buyer_events_open_only_one_unread_interval_and_a_repeat_is_idempotent(db, monkeypatch):
    from app import services
    from app.config import Settings
    from app.wb_client import EventPage

    db.add(ChatReadCoverageStart(account_id="zhelezoglo", started_at=AT-timedelta(hours=1)))
    events = [{"chatID": "same", "eventID": value, "sender":"buyer", "message":"fixture",
               "addTimestamp": AT.isoformat()} for value in ("one", "two")]
    class Source:
        def __init__(self, *args): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def list_chats(self): return []
        async def get_events(self, cursor): return EventPage(events, None)
    monkeypatch.setattr(services, "WBChatClient", Source)
    bind_fixture(db, "zhelezoglo")
    db.commit()
    config = Settings(_env_file=None, app_mode="live", wb_token_zhelezoglo=fixture_token_for("zhelezoglo"))
    assert asyncio.run(services.sync_account(db, config, "zhelezoglo"))["events"] == 2
    assert asyncio.run(services.sync_account(db, config, "zhelezoglo"))["events"] == 0
    assert db.get(Chat, 1).unread == 2 and db.query(ChatUnreadInterval).count() == 1
    assert staff_metrics(db, ["zhelezoglo"])["total_items"] == 0
