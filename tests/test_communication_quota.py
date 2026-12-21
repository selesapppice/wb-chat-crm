from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.communication_quota import list_wait, reserve_list_turn
from app.database import Base
from app.models import Account, SyncState


BASIC = "test.eyJhY2MiOjEsInQiOmZhbHNlfQ.test"  # Synthetic claims: acc=1, t=false.
STAMP = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch):
    async def blocked(*args, **kwargs):
        pytest.fail("The synthetic scheduler must not call WB")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked)


def test_background_pass_does_not_starve_archive_or_links(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from app import case_services, feedback_archive, review_link_sync

    engine = _database(tmp_path)
    stamp = [STAMP]
    acquired = []

    async def skipped(*args):
        return {"changed": False, "skipped": True}

    def worker(source):
        async def run(db, settings, account, token):
            if reserve_list_turn(db, account, source, token, now=stamp[0]):
                acquired.append(source)
            return {"changed": False}
        return run

    for name in ("sync_return_cache", "sync_return_history_cache", "sync_product_cache",
                 "sync_order_cache", "sync_item_rating", "sync_order_feed", "sync_catalog_cache"):
        monkeypatch.setattr(case_services, name, skipped)
    monkeypatch.setattr(case_services, "sync_feedback_cache", worker("feedbacks"))
    monkeypatch.setattr(case_services, "sync_question_cache", worker("questions"))
    monkeypatch.setattr(review_link_sync, "sync_review_links", worker("feedback_links"))
    monkeypatch.setattr(feedback_archive, "sync_feedback_archive", worker("feedback_archive"))
    try:
        for _ in range(8):
            # A fresh session models restart: order comes from the durable quota slot.
            with Session(engine) as db:
                asyncio.run(case_services.enrich_account_case_data(
                    db, SimpleNamespace(demo_mode=False), "zhelezoglo", BASIC))
            stamp[0] += timedelta(minutes=12)
        assert acquired == ["feedbacks", "feedback_links", "questions", "feedback_archive"] * 2
        from app.communication_quota import background_source_order
        with Session(engine) as db:
            assert background_source_order(db, "darashina", BASIC)[0] == "feedbacks"
            assert background_source_order(db, "zhelezoglo", "regular")[0] == "feedbacks"
    finally:
        engine.dispose()


def _database(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'quota.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([Account(id=name, name=name, token_env="TEST") for name in ("zhelezoglo", "darashina")])
        db.commit()
    return engine


def test_shared_slot_survives_restart_and_alternates_only_with_an_eligible_peer(tmp_path):
    engine = _database(tmp_path)
    try:
        with Session(engine) as db:
            assert reserve_list_turn(db, "zhelezoglo", "feedbacks", BASIC, now=STAMP)
        with Session(engine) as db:
            almost = STAMP + timedelta(minutes=11, seconds=59)
            due = STAMP + timedelta(minutes=12)
            assert list_wait(db, "zhelezoglo", "questions", BASIC, now=almost)[1] == due
            assert not reserve_list_turn(db, "zhelezoglo", "questions", BASIC, now=almost)
            assert reserve_list_turn(db, "darashina", "feedbacks", BASIC, now=almost)
            assert not reserve_list_turn(db, "zhelezoglo", "feedbacks", BASIC, now=due)
            assert reserve_list_turn(db, "zhelezoglo", "questions", BASIC, now=due)
            db.add(SyncState(account_id="zhelezoglo", source="feedbacks", last_sync_at=due,
                             last_error="WB API 403", status="error"))
            db.commit()
            assert reserve_list_turn(db, "zhelezoglo", "questions", BASIC, now=due + timedelta(minutes=12))
    finally:
        engine.dispose()


def test_legacy_requests_and_wb_shared_429_hold_both_lists(tmp_path):
    engine = _database(tmp_path)
    try:
        with Session(engine) as db:
            db.add(SyncState(account_id="zhelezoglo", source="feedbacks", last_sync_at=STAMP,
                             status="success"))
            db.commit()
            assert not reserve_list_turn(db, "zhelezoglo", "questions", BASIC, now=STAMP)
            due = STAMP + timedelta(minutes=12)
            assert list_wait(db, "zhelezoglo", "questions", "regular", now=STAMP)[1] == due
            assert not reserve_list_turn(db, "zhelezoglo", "questions", "regular", now=STAMP)
            assert reserve_list_turn(db, "zhelezoglo", "questions", "regular", now=due)
            db.add(SyncState(account_id="zhelezoglo", source="questions", last_sync_at=due,
                             status="error", last_error="WB API 429"))
            db.commit()
            later = due + timedelta(hours=3)
            for kind in ("questions", "feedbacks"):
                assert list_wait(db, "zhelezoglo", kind, "regular", now=due)[1] == later
                assert not reserve_list_turn(db, "zhelezoglo", kind, BASIC, now=later - timedelta(seconds=1))
            assert reserve_list_turn(db, "zhelezoglo", "feedbacks", "regular", now=later)
    finally:
        engine.dispose()


def test_simultaneous_workers_can_only_reserve_one_request(tmp_path):
    engine = _database(tmp_path)
    barrier = Barrier(2)

    def claim(source):
        with Session(engine) as db:
            barrier.wait(timeout=10)
            return reserve_list_turn(db, "zhelezoglo", source, BASIC, now=STAMP)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(claim, ("feedbacks", "questions"))) == [False, True]
    finally:
        engine.dispose()


def test_archive_error_holds_all_communication_sources_only_in_its_cabinet(tmp_path):
    from app.communication_quota import COMMUNICATION_SOURCES
    engine = _database(tmp_path)
    try:
        with Session(engine) as db:
            db.add(SyncState(account_id='zhelezoglo', source='feedback_archive',
                status='error', last_sync_at=STAMP, last_error='HTTP 429'))
            db.commit()
            for source in COMMUNICATION_SOURCES:
                assert list_wait(db,'zhelezoglo',source,'regular',now=STAMP)[1] == STAMP+timedelta(hours=3)
                assert list_wait(db,'darashina',source,'regular',now=STAMP) is None
                assert list_wait(db,'zhelezoglo',source,'regular',now=STAMP+timedelta(hours=3)) is None
    finally:
        engine.dispose()


def test_unknown_failure_is_not_reported_as_confirmed_wb_rate_limit(tmp_path):
    engine = _database(tmp_path)
    try:
        with Session(engine) as db:
            state = SyncState(account_id="zhelezoglo", source="feedback_links",
                              status="error", last_sync_at=STAMP, last_error="HTTPError")
            db.add(state)
            db.commit()
            reason, due = list_wait(db, "zhelezoglo", "feedbacks", "regular", now=STAMP)
            assert "не подтверждено" in reason
            assert due == STAMP + timedelta(hours=3)
            state.last_error = "WBCaseHTTPError HTTP 429"
            db.commit()
            reason, confirmed_due = list_wait(db, "zhelezoglo", "feedbacks", "regular", now=STAMP)
            assert reason.startswith("WB ограничил")
            assert confirmed_due == due
    finally:
        engine.dispose()
