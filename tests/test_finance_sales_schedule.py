"""Local finance import resumes by cursor and never writes an invented payout."""

import asyncio
import json
import threading
from datetime import datetime, timezone, timedelta

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
import pytest

from app.config import Settings
from app.database import Base
from app.finance_sales_schedule import SOURCE, COLLECTION_SCOPE, HISTORY_START, permitted, refresh_once, history_coverage
from app.models import Account, SyncState
from app.source_status import source_panel


NOW = datetime(2026, 12, 7, 11, 0, tzinfo=timezone.utc)


def test_enrichment_and_conflicts_are_visible_after_import(tmp_path):
    engine, sessions, settings = _setup(tmp_path)
    def importer(*args):
        return {"status": "complete", "added": 0, "updated": 2, "conflicts": 1}
    try:
        assert asyncio.run(refresh_once(sessions, settings, importer=importer, clock=lambda: NOW)) == "sales_report_conflicts"
        with sessions() as db:
            state = db.scalar(select(SyncState).where(SyncState.source == SOURCE))
            assert state.last_changed and state.last_result_count == 2
            assert state.last_error == "sales_report_conflicts:1"
            assert state.status == "error" and state.last_success_at is None
            assert json.loads(state.cursor)["start"] == HISTORY_START.isoformat()
            assert history_coverage(state, NOW.date())["checked_days"] == 0
            panel = source_panel(db, settings, manager=True, now=NOW)
            source = next(s for s in panel["accounts"][0]["sources"] if s["id"] == SOURCE)
            assert "противоречия" in source["last_error"]
            assert source["last_result_count"] == 2
        assert asyncio.run(refresh_once(sessions, settings, importer=importer, clock=lambda: NOW)) == "backoff"
    finally:
        engine.dispose()


def _setup(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'finance.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as db:
        db.add(Account(id="zhelezoglo", name="Пилот", token_env="TEST"))
    settings = Settings(_env_file=None, app_mode="live", active_accounts="zhelezoglo",
                        database_url=f"sqlite:///{tmp_path / 'finance.db'}",
                        finance_sales_auto_refresh=True)
    return engine, sessions, settings


def test_finance_schedule_resumes_cursor_and_windows(tmp_path):
    engine, sessions, settings = _setup(tmp_path)
    calls = []

    def importer(start, end, cursor, max_pages):
        calls.append((start, end, cursor, max_pages))
        return {"status": "page_limit", "next_rrd_id": 55, "added": 3} if len(calls) == 1 else {
            "status": "complete", "next_rrd_id": None, "added": 0}

    try:
        assert permitted(settings)
        assert asyncio.run(refresh_once(sessions, settings, importer=importer, clock=lambda: NOW)) == "page_limit"
        assert calls[0][2:] == (0, 3)
        assert asyncio.run(refresh_once(sessions, settings, importer=importer, clock=lambda: NOW)) == "next_window"
        assert calls[1][0:3] == (*calls[0][:2], 55)
        with sessions() as db:
            state = db.scalar(select(SyncState).where(SyncState.source == SOURCE))
            checkpoint = json.loads(state.cursor)
            assert checkpoint["start"] > calls[0][1] and checkpoint["rrd_id"] == 0
            assert state.last_success_at is None
    finally:
        engine.dispose()


def test_old_chat_only_pass_is_replayed_once_for_whole_cabinet(tmp_path):
    engine, sessions, settings = _setup(tmp_path)
    calls = []
    def importer(start, end, cursor, max_pages):
        calls.append((start, end, cursor))
        return {"status": "complete", "added": 1}
    try:
        with sessions.begin() as db:
            db.add(SyncState(account_id="zhelezoglo", source=SOURCE, status="success",
                             last_success_at=NOW, cursor=None))
        assert asyncio.run(refresh_once(sessions, settings, importer=importer, clock=lambda: NOW)) == "next_window"
        assert calls[0][0] == HISTORY_START.isoformat()
        assert asyncio.run(refresh_once(sessions, settings, importer=importer, clock=lambda: NOW)) == "next_window"
        assert calls[1][0] > calls[0][1]
        with sessions.begin() as db:
            row = db.scalar(select(SyncState).where(SyncState.source == SOURCE))
            row.cursor = json.dumps(dict(scope=COLLECTION_SCOPE, start=NOW.date().isoformat(),
                                         end=NOW.date().isoformat(), rrd_id=0))
        assert asyncio.run(refresh_once(sessions, settings, importer=importer, clock=lambda: NOW)) == "complete"
        assert asyncio.run(refresh_once(sessions, settings, importer=importer, clock=lambda: NOW)) == "fresh"
        assert len(calls) == 3
    finally:
        engine.dispose()


def test_finance_schedule_retries_errors_after_backoff(tmp_path):
    engine, sessions, settings = _setup(tmp_path)
    calls = []

    def importer(*args):
        calls.append(args)
        return {"status": "wb_error", "added": 0}

    try:
        assert asyncio.run(refresh_once(sessions, settings, importer=importer, clock=lambda: NOW)) == "wb_error"
        assert asyncio.run(refresh_once(sessions, settings, importer=importer, clock=lambda: NOW)) == "backoff"
        assert len(calls) == 1
        settings.active_accounts = "zhelezoglo,darashina"
        assert not permitted(settings)
    finally:
        engine.dispose()


def test_shutdown_waits_for_importer_and_preserves_checkpoint(tmp_path):
    engine, sessions, settings = _setup(tmp_path)
    entered, release = threading.Event(), threading.Event()

    def importer(*args):
        entered.set()
        assert release.wait(5)
        return {"status": "complete", "added": 1}

    async def scenario():
        task = asyncio.create_task(refresh_once(sessions, settings, importer=importer, clock=lambda: NOW))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            await asyncio.sleep(.05)
            assert not task.done(), "Database ownership must outlive the importer thread"
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    try:
        asyncio.run(scenario())
        with sessions() as db:
            state = db.scalar(select(SyncState).where(SyncState.source == SOURCE))
            assert state.status == "running" and state.last_success_at is None
            assert json.loads(state.cursor)["rrd_id"] == 0
    finally:
        release.set()
        engine.dispose()


def test_provider_pause_outlives_default_backoff(tmp_path):
    engine, sessions, settings = _setup(tmp_path)
    calls = []
    def importer(*args):
        calls.append(args)
        return {"status": "wb_rate_limited", "retry_at": (NOW + timedelta(hours=4)).isoformat()}
    try:
        assert asyncio.run(refresh_once(sessions, settings, importer=importer, clock=lambda: NOW)) == "wb_rate_limited"
        assert asyncio.run(refresh_once(sessions, settings, importer=importer,
                                       clock=lambda: NOW + timedelta(hours=2))) == "backoff"
        assert len(calls) == 1
    finally:
        engine.dispose()


def test_history_progress_excludes_unfinished_pages_and_survives_error(tmp_path):
    engine, sessions, settings = _setup(tmp_path)
    outcomes = iter([{"status": "page_limit", "next_rrd_id": 55},
                     {"status": "complete"}, {"status": "wb_error"}])
    def importer(*args):
        return next(outcomes)
    def progress():
        with sessions() as db:
            state = db.scalar(select(SyncState).where(SyncState.source == SOURCE))
            return history_coverage(state, NOW.date())
    try:
        assert asyncio.run(refresh_once(sessions, settings, importer=importer, clock=lambda: NOW)) == "page_limit"
        assert progress()["checked_days"] == 0
        assert asyncio.run(refresh_once(sessions, settings, importer=importer, clock=lambda: NOW)) == "next_window"
        checked = progress()
        assert checked["checked_days"] == 31 and checked["through"] == "2024-02-28"
        assert asyncio.run(refresh_once(sessions, settings, importer=importer, clock=lambda: NOW)) == "wb_error"
        assert progress() == checked
        with sessions.begin() as db:
            state = db.scalar(select(SyncState).where(SyncState.source == SOURCE))
            state.last_success_at = NOW
            state.cursor = json.dumps(dict(scope=COLLECTION_SCOPE, start="2026-12-01", end="2026-12-08", rrd_id=0))
        with sessions() as db:
            state = db.scalar(select(SyncState).where(SyncState.source == SOURCE))
            coverage = history_coverage(state, NOW.date() + timedelta(days=1))
            assert coverage["through"] == NOW.date().isoformat()
            assert coverage["checked_days"] == coverage["total_days"] - 1
            state.cursor = json.dumps(dict(scope="old_unverified_scope", start="2026-12-01", end="2026-12-08", rrd_id=0))
            assert history_coverage(state, NOW.date()) is None
    finally:
        engine.dispose()
