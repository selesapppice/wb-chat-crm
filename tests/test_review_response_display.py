"""One answer state for the chat, detailed review, list and verified reply receipt."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from starlette.requests import Request

from app import workspace_modules as workspace
from app.case_services import cache_order_from_chat, case_card_payload
from app.database import Base
from app.models import Account, Chat, ReplyActionLog, ReviewSnapshot
from app.review_answer_evidence import EVIDENCE_KEY, review_answer_state
from app.review_f12 import ANSWER_SOURCE_KEY, F12_KEY


ACCOUNT = "zhelezoglo"
FEEDBACK = "test-review"
TEXT = "Спасибо за отзыв"


@pytest.fixture
def sample(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, autoflush=False, expire_on_commit=False) as db:
        db.add(Account(id=ACCOUNT, name="Тест", token_env="TEST"))
        db.flush()
        chat = Chat(account_id=ACCOUNT, wb_chat_id="test-chat", raw_json=json.dumps({"goodCard": {"rid": "rid-1"}}))
        row = ReviewSnapshot(account_id=ACCOUNT, feedback_id=FEEDBACK, rid="rid-1", rating=3,
                             current_text="Тестовый отзыв", raw_json=json.dumps({"preserved": "yes"}))
        db.add_all([chat, row])
        db.flush()
        cache_order_from_chat(db, chat)
        db.commit()
        monkeypatch.setattr(workspace, "_reply_access", lambda *args: "test")
        monkeypatch.setattr(workspace, "get_settings", lambda: SimpleNamespace(demo_mode=False,
            wb_feedbacks_api_base_url="https://example.invalid", wb_marketplace_api_base_url="https://example.invalid"))
        monkeypatch.setattr(workspace, "WBCaseClient", lambda *args: pytest.fail("Unexpected WB client"))
        yield db, row, chat
    engine.dispose()


def submit(db):
    request = Request({"type": "http", "method": "POST", "path": "/api/workspace/answers",
                       "scheme": "http", "server": ("testserver", 80), "client": ("testclient", 1234),
                       "headers": [(b"host", b"testserver")]})
    request.state.auth_user = SimpleNamespace(id=1, role="employee")
    return asyncio.run(workspace.send_official_reply(
        "review", ACCOUNT, FEEDBACK, workspace.SendReplyBody(text=TEXT, confirmation=FEEDBACK), request, db))


def inject_wb(monkeypatch, before, after):
    calls = []

    class Fake:
        def verify_case_quota(self, account_id, settings, kind):
            assert (account_id, kind) == (ACCOUNT, "review")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get_feedback(self, source_id):
            assert source_id == FEEDBACK
            calls.append("get")
            return {"data": before if len(calls) == 1 else after, "error": False}

        async def answer_feedback(self, source_id, text):
            assert (source_id, text) == (FEEDBACK, TEXT)
            calls.append("post")
            return {"error": False}

    monkeypatch.setattr(workspace, "WBCaseClient", lambda *args: Fake())
    return calls


@pytest.mark.parametrize("state,confirmed", [
    ("answered", True), ("answered", False), ("unanswered", False), ("unknown", False), ("rating_only", False),
])
def test_chat_and_review_separate_historical_text(sample, state, confirmed):
    db, row, chat = sample
    if state == "rating_only":
        row.current_text = None
    row.seller_answer_text = "Сохранённый ответ"
    row.seller_answer_updated_at = datetime(2026, 12, 3, tzinfo=timezone.utc)
    row.raw_json = json.dumps({EVIDENCE_KEY: {"state": state, "source": "official", "text_confirmed": confirmed},
                               ANSWER_SOURCE_KEY: "official"})
    db.commit()
    assert review_answer_state(row, row.raw_json) == state
    current = row.seller_answer_text if confirmed else None
    historical = None if confirmed else row.seller_answer_text
    for focus in (None, FEEDBACK):
        item = workspace.workspace_reviews(db, account_id=ACCOUNT, feedback_id=focus)["items"][0]
        assert item["answer_state"] == state
        assert (item["seller_answer"], item["previous_seller_answer"]) == (current, historical)
        assert bool(item["seller_answer_updated_at"]) == confirmed
        assert bool(item["previous_seller_answer_updated_at"]) != confirmed
    review = case_card_payload(db, chat, demo=False)["review"]
    assert review["answer_state"] == state
    assert bool(review["seller_answer"]) == (state == "answered")
    assert (review["seller_answer"] or {}).get("text") == current
    assert (review["previous_seller_answer"] or {}).get("text") == historical


@pytest.mark.parametrize("state,text", [("answered", None), ("rating_only", None), ("unknown", "Прежний ответ")])
def test_cannot_reply_based_on_empty_current_text_alone(sample, state, text):
    db, row, _ = sample
    if state == "rating_only":
        row.current_text = None
    row.seller_answer_text = text
    row.raw_json = json.dumps({EVIDENCE_KEY: {"state": state, "source": "official", "text_confirmed": False}})
    db.commit()
    with pytest.raises(HTTPException) as exc:
        submit(db)
    assert exc.value.status_code == 409
    assert db.scalar(select(ReplyActionLog)) is None


def test_incomplete_preflight_stops_before_post(sample, monkeypatch):
    db, _, _ = sample
    calls = inject_wb(monkeypatch, {"id": FEEDBACK}, None)
    with pytest.raises(HTTPException) as exc:
        submit(db)
    assert exc.value.status_code == 409 and calls == ["get"]
    assert db.scalar(select(ReplyActionLog)) is None


@pytest.mark.parametrize("after", [
    {"id": "unrelated", "answer": {"text": TEXT}},
    {"id": FEEDBACK, "answer": {"text": "Другая редакция"}},
    {"id": FEEDBACK, "answer": {"text": TEXT}, "isAnswered": False},
    {"id": FEEDBACK, "answer": None},
])
def test_unverified_receipt_does_not_change_review(sample, monkeypatch, after):
    db, row, _ = sample
    saved = row.raw_json
    calls = inject_wb(monkeypatch, {"id": FEEDBACK, "answer": None}, after)
    assert submit(db)["status"] == "accepted_unverified"
    assert calls == ["get", "post", "get"]
    db.refresh(row)
    assert row.seller_answer_text is None and row.raw_json == saved
    with pytest.raises(HTTPException) as exc:
        submit(db)
    assert exc.value.status_code == 409 and len(calls) == 3


def test_verified_answer_and_receipt_are_visible_on_reload(sample, monkeypatch):
    db, row, chat = sample
    previous_fetch = datetime.now(timezone.utc) - timedelta(days=1)
    row.last_seen_at = previous_fetch
    row.raw_json = json.dumps({"preserved": "yes", "feedbackInfo": {"rid": "rid-1"}})
    db.commit()
    calls = inject_wb(monkeypatch, {"id": FEEDBACK, "answer": None},
                      {"id": FEEDBACK, "answer": {"text": TEXT, "createdDate": "2026-12-07T00:00:00Z"}})
    assert submit(db)["status"] == "verified"
    assert calls == ["get", "post", "get"]
    db.expire_all()
    item = workspace.workspace_reviews(db, account_id=ACCOUNT, feedback_id=FEEDBACK)["items"][0]
    assert item["answer_state"] == "answered" and item["seller_answer"] == TEXT
    assert item["reply_action_status"] == "verified"
    assert json.loads(row.raw_json)["preserved"] == "yes"
    assert json.loads(row.raw_json)[ANSWER_SOURCE_KEY] == "official"
    assert json.loads(row.raw_json)[F12_KEY]["observed_at"] == previous_fetch.isoformat()
    assert item["seller_answer_updated_at"].startswith("2026-12-07")
    assert case_card_payload(db, chat, demo=False)["review"]["seller_answer"]["text"] == TEXT


def test_old_verification_does_not_overwrite_a_newer_snapshot(sample):
    db, row, _ = sample
    now = datetime.now(timezone.utc)
    row.seller_answer_text = "Новая редакция"
    row.last_seen_at = now + timedelta(minutes=1)
    db.commit()
    workspace._store_verified_review_answer(db, ACCOUNT, FEEDBACK, {"id": FEEDBACK, "answer": {"text": TEXT}}, now)
    db.commit()
    db.refresh(row)
    assert row.seller_answer_text == "Новая редакция"
