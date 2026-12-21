import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, ReviewSnapshot, utcnow
from app.review_link_sync import sync_linked_reviews
from app.review_details import review_details


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        session.add_all([Account(id=x, name=x, token_env="TEST") for x in ("a", "b")])
        session.add(ReviewSnapshot(account_id="a", feedback_id="parent", nm_id="123", rid="rid",
            current_text="Original", rating=1, raw_json=json.dumps({"id":"parent", "childFeedbackId":"child"})))
        session.add(ReviewSnapshot(account_id="b", feedback_id="child", nm_id="123", current_text="Other cabinet"))
        session.commit()
        yield session
    engine.dispose()


def child(**changes):
    return {"data": {"id":"child", "parentFeedbackId":"parent", "text":"Updated",
        "productValuation":5, "productDetails":{"nmId":123}, "createdDate":"2026-12-01T10:00:00Z", **changes}}


def test_missing_child_is_loaded_once_and_drawer_has_both_versions(db):
    calls = []
    async def fetch(key):
        calls.append(key)
        return child()
    now = utcnow()
    assert asyncio.run(sync_linked_reviews(db, "a", fetch, now=now))["loaded"] == 1
    parent = db.scalar(select(ReviewSnapshot).where(ReviewSnapshot.account_id=="a", ReviewSnapshot.feedback_id=="parent"))
    view = review_details(db, [parent])[parent.id]
    assert view["first_version"]["text"] == "Original"
    assert view["current_version"]["text"] == "Updated"
    assert asyncio.run(sync_linked_reviews(db, "a", fetch, now=now))["skipped"]
    assert asyncio.run(sync_linked_reviews(db, "a", fetch, now=now+timedelta(hours=4)))["attempted"] == 0
    assert calls == ["child"]
    assert db.scalar(select(func.count()).select_from(ReviewSnapshot)) == 3


def test_imported_child_updates_rating_without_inflating_incoming_reviews(db):
    from datetime import date, datetime
    from app.analytics_overview import overview, overview_records, Window
    from app.product_analytics import _review_facts
    parent = db.scalar(select(ReviewSnapshot).where(ReviewSnapshot.account_id=="a"))
    parent.review_created_at = datetime(2026, 11, 1)
    db.commit()
    november = Window(date(2026, 11, 1), date(2026, 11, 30))
    december = Window(date(2026, 12, 1), date(2026, 12, 31))
    before = overview(db, ["a"], november)["values"]
    assert before["reviews"] == 1 and before["average"] == 1
    async def fetch(key):
        return child()
    assert asyncio.run(sync_linked_reviews(db, "a", fetch))["loaded"] == 1
    after = overview(db, ["a"], november)["values"]
    assert after["reviews"] == 1 and after["average"] == 5
    assert after["review_supplements"] == 0
    current = overview(db, ["a"], december)["values"]
    assert current["reviews"] == 0 and current["review_supplements"] == 1
    detail = overview_records(db, ["a"], december, "review_supplements", 1, 20)
    assert len(detail["items"]) == 1 and detail["items"][0]["source_id"] == "child"
    facts = [fact for fact in _review_facts(db, ["a"]) if fact.kind == "review"]
    assert len(facts) == 1 and facts[0].rating == 5


@pytest.mark.parametrize("changes", [{"id":"wrong"}, {"parentFeedbackId":"wrong"},
    {"productDetails":{"nmId":456}}, {"rid":"different"}])
def test_unconfirmed_relationship_is_not_saved(db, changes):
    async def fetch(key):
        return child(**changes)
    result = asyncio.run(sync_linked_reviews(db, "a", fetch))
    assert result["loaded"] == 0 and result["partial"]
    assert db.scalar(select(func.count()).select_from(ReviewSnapshot)) == 2


def test_failure_reserves_cooldown_without_exposing_exception(db):
    calls = []
    async def fetch(key):
        calls.append(key)
        raise RuntimeError("secret must not escape")
    now = utcnow()
    result = asyncio.run(sync_linked_reviews(db, "a", fetch, now=now))
    assert result["error"] == "RuntimeError"
    assert asyncio.run(sync_linked_reviews(db, "a", fetch, now=now+timedelta(minutes=1)))["skipped"]
    assert calls == ["child"]


def test_second_worker_cannot_fetch_while_first_is_waiting(db):
    now = utcnow()
    async def forbidden(key):
        pytest.fail("Second worker must not contact WB")
    async def fetch(key):
        with Session(db.get_bind()) as second:
            assert (await sync_linked_reviews(second, "a", forbidden, now=now))["skipped"]
        return child()
    assert asyncio.run(sync_linked_reviews(db, "a", fetch, now=now))["loaded"] == 1


def test_three_request_budget_and_round_robin_after_missing_entries(db):
    for index in range(5):
        db.add(ReviewSnapshot(account_id="a", feedback_id=f"owner-{index}",
            raw_json=json.dumps({"id":f"owner-{index}", "childFeedbackId":f"target-{index}"})))
    db.commit()
    calls = []
    async def fetch(key):
        calls.append(key)
        return {"error": True}
    now = utcnow()
    for offset in (0, 4):
        result = asyncio.run(sync_linked_reviews(db, "a", fetch, now=now+timedelta(hours=offset)))
        assert result["attempted"] == 3 and result["loaded"] == 0
    assert len(set(calls)) == 6


def test_conflicting_parents_are_not_guessed(db):
    db.add(ReviewSnapshot(account_id="a", feedback_id="another-parent",
        raw_json=json.dumps({"id":"another-parent", "childFeedbackId":"child"})))
    db.commit()
    async def forbidden(key):
        pytest.fail("Ambiguous relationship must not be fetched")
    assert asyncio.run(sync_linked_reviews(db, "a", forbidden))["attempted"] == 0


@pytest.mark.parametrize("code", [404, 401, 403, 429, 503])
def test_http_errors_are_safe_and_not_found_advances_cursor(db, code):
    from app.models import SyncState
    from app.wb_case_client import WBCaseHTTPError
    async def fetch(key):
        raise WBCaseHTTPError(code, "secret response")
    result = asyncio.run(sync_linked_reviews(db, "a", fetch))
    state = db.scalar(select(SyncState).where(SyncState.account_id=="a"))
    assert result["partial"] and "secret" not in (state.last_error or "")
    if code == 404:
        assert state.cursor == "child" and result["error"] is None
    else:
        assert state.cursor is None and f"HTTP {code}" in result["error"]


def test_failed_commit_does_not_count_unsaved_child_and_retry_is_idempotent(db, monkeypatch):
    from app.models import SyncState, ReviewVersion
    commit = db.commit
    commits = 0
    def fail_second_commit():
        nonlocal commits
        commits += 1
        if commits == 2:
            raise RuntimeError("injected disk write failure")
        return commit()
    monkeypatch.setattr(db, "commit", fail_second_commit)
    async def fetch(key):
        return child()
    now = utcnow()
    failed = asyncio.run(sync_linked_reviews(db, "a", fetch, now=now))
    assert failed["loaded"] == 0 and not failed["changed"]
    assert db.scalar(select(func.count()).select_from(ReviewSnapshot)) == 2
    assert db.scalar(select(func.count()).select_from(ReviewVersion)) == 0
    state = db.scalar(select(SyncState).where(SyncState.account_id=="a"))
    assert state.cursor is None and state.last_result_count == 0
    retry = asyncio.run(sync_linked_reviews(db, "a", fetch, now=now+timedelta(hours=4)))
    assert retry["loaded"] == 1
    assert db.scalar(select(func.count()).select_from(ReviewSnapshot)) == 3
    assert db.scalar(select(func.count()).select_from(ReviewVersion)) == 1


@pytest.mark.parametrize("basic,occupied,expected", [(False,False,1),(True,False,1),(True,True,0)])
def test_worker_respects_shared_basic_slot_and_disables_hidden_retries(db, monkeypatch, basic, occupied, expected):
    from types import SimpleNamespace
    from app import wb_case_client
    from app.models import CommunicationListSlot
    from app.review_link_sync import sync_review_links, interval_minutes
    calls = []
    class Client:
        def __init__(self, *args): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get_feedback(self, target, *, retry):
            calls.append(target)
            assert retry is False
            return child()
    monkeypatch.setattr(wb_case_client, "WBCaseClient", Client)
    monkeypatch.setattr(wb_case_client, "basic_wb_token", lambda token: basic)
    if occupied:
        db.add(CommunicationListSlot(account_id="a", last_source="questions", reserved_at=utcnow()))
        db.commit()
    settings=SimpleNamespace(demo_mode=False,active_account_ids=["a"],wb_feedbacks_api_base_url="unused",
                             wb_marketplace_api_base_url="unused")
    result=asyncio.run(sync_review_links(db,settings,"a","fake"))
    assert result["loaded"] == expected and len(calls) == expected
    assert interval_minutes(None, basic) == (180 if basic else 5)
    assert interval_minutes(SimpleNamespace(status="error"), False) == 180
