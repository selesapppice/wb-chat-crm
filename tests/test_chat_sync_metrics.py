"""Synthetic chat check records only. No WB connection or live database."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.chat_sync_metrics import chat_sync_metrics
from app.models import Account, SyncLog


PILOT = "zhelezoglo"
NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Account.__table__.create(engine)
    SyncLog.__table__.create(engine)
    with Session(engine) as session:
        session.add(Account(id=PILOT, name="Железогло", token_env="TEST"))
        session.commit()
        yield session
    engine.dispose()


def add(db, seconds_ago, status="success", duration=1, **kwargs):
    end = NOW - timedelta(seconds=seconds_ago)
    db.add(SyncLog(account_id=PILOT, started_at=end - timedelta(seconds=duration),
                   finished_at=None if status == "running" else end, status=status, **kwargs))


def test_no_confirmed_check_cannot_establish_gap(db):
    for status in ("partial", "error", "running", "syncing"):
        add(db, 90, status, events_received=15)
    add(db, 70, error="failed")
    add(db, 65, duration=-1)
    add(db, -1)
    db.add(SyncLog(account_id=PILOT, status="success", started_at=NOW, finished_at=None))
    result = chat_sync_metrics(db, PILOT, NOW)
    assert result["interval_count"] == result["gap_count"] == result["success_count"] == 0
    assert all(result[key] is None for key in (
        "median_interval_seconds", "max_interval_seconds", "last_success_at", "current_gap_seconds",
        "longest_gap_seconds", "age_seconds", "last_gap",
    ))


def test_zero_events_and_snapshot_still_count_once_at_completion(db):
    add(db, 60, chats_received=100)
    add(db, 141, duration=12)
    add(db, 120)
    add(db, 120)
    result = chat_sync_metrics(db, PILOT, NOW.astimezone(timezone(timedelta(hours=3))))
    assert result["success_count"] == 3
    assert result["interval_count"] == 2
    assert result["median_interval_seconds"] == 40.5
    assert result["max_interval_seconds"] == result["gap_threshold_seconds"] == 60
    assert result["age_seconds"] == 60
    assert result["gap_count"] == result["current_gap_seconds"] == result["longest_gap_seconds"] == 0
    assert result["last_gap"] is None


def test_first_success_exactly_at_boundary_uses_only_one_predecessor(db):
    for age in (100000, 86500, 86400, 86380, 86360, 86340, 30):
        add(db, age)
    add(db, 600, "partial", events_received=2)
    add(db, 300, "error")
    result = chat_sync_metrics(db, PILOT, NOW.replace(tzinfo=None))
    assert result["success_count"] == result["interval_count"] == 5
    assert result["gap_count"] == 2
    assert result["median_interval_seconds"] == 20
    assert result["longest_gap_seconds"] == result["max_interval_seconds"] == 86310
    assert result["current_gap_seconds"] == 0
    assert result["last_gap"] == {"started_at": (NOW - timedelta(seconds=86340)).isoformat(),
                                  "ended_at": result["last_success_at"], "duration_seconds": 86310}


def test_interruption_survives_restart_and_recovery(db):
    add(db, 90000)
    add(db, 600, "running")
    db.commit()
    with Session(db.get_bind()) as fresh:
        current = chat_sync_metrics(fresh, PILOT, NOW)
        assert current["success_count"] == current["interval_count"] == 0
        assert current["max_interval_seconds"] is None
        assert current["age_seconds"] == current["current_gap_seconds"] == 90000
        assert current["last_gap"]["ended_at"] is None
        assert current["gap_count"] == 1
        add(fresh, 20)
        recovered = chat_sync_metrics(fresh, PILOT, NOW)
        assert recovered["current_gap_seconds"] == 0
        assert recovered["last_gap"]["ended_at"] == (NOW - timedelta(seconds=20)).isoformat()
        assert recovered["gap_count"] == 1
        assert recovered["longest_gap_seconds"] == recovered["max_interval_seconds"] == 89980


def test_gap_reasons_are_scoped_bounded_and_redacted(db, monkeypatch):
    from app import chat_sync_metrics as monitor
    monkeypatch.setattr(monitor, "local_sleep_periods", lambda: (
        (NOW - timedelta(seconds=595), NOW - timedelta(seconds=510)),))
    for age in (900, 800, 700, 600, 500, 400, 300, 200):
        add(db, age, events_received=3 if age == 500 else 0)
    add(db, 450, "partial", error="page_limit")
    add(db, 350, "error", error="sensitive-value")
    add(db, 250, "partial", error="page_position")
    add(db, 140, "running")
    db.add(SyncLog(account_id="other", status="error", started_at=NOW-timedelta(seconds=550),
                   finished_at=NOW-timedelta(seconds=549)))
    data = chat_sync_metrics(db, PILOT, NOW)
    assert data["gap_count"] == 8 and "sensitive-value" not in str(data)
    pending, repeat, failed, limit, sleep = data["recent_gaps"]
    assert pending["unfinished_attempts"] == 1 and pending["recovered_events"] is None
    assert pending["ended_at"] is None and pending["duration_seconds"] == 200
    assert repeat["partial_attempts"] == 1 and "следующей странице" in repeat["reason"]
    assert failed["failed_attempts"] == 1 and failed["recovered_events"] == 0
    assert limit["partial_attempts"] == 1 and "20 страниц" in limit["reason"]
    assert "Windows" in sleep["reason"] and sleep["recovered_events"] == 3
    assert sleep["failed_attempts"] == 0 and sleep["duration_seconds"] == 100


def test_no_wake_evidence_means_unknown_not_an_outage(db):
    add(db, 240)
    add(db, 10, events_received=0)
    gap, = chat_sync_metrics(db, PILOT, NOW)["recent_gaps"]
    assert "неизвестна" in gap["reason"] and gap["recovered_events"] == 0


def test_open_gap_is_not_a_completed_check_or_interval(db):
    for age in (400, 180, 160):
        add(db, age)
    result = chat_sync_metrics(db, PILOT, NOW)
    assert result["success_count"] == 3
    assert result["gap_count"] == result["interval_count"] == 2
    assert result["median_interval_seconds"] == 120
    assert result["longest_gap_seconds"] == 220
    assert result["current_gap_seconds"] == result["last_gap"]["duration_seconds"] == 160
    assert result["last_gap"]["ended_at"] is None
