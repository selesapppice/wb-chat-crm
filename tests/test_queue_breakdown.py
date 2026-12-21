"""Unread queue snapshots, transitions and drill-downs must describe the same chats."""
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import staff_analytics
from app.database import Base
from app.models import Account, Chat, ChatReadCoverageStart, ChatUnreadInterval, SyncLog, User
from app.staff_analytics import staff_metrics


A, B = "synthetic-a", "synthetic-b"
DAY = date(2026, 12, 5)
START = datetime(2026, 12, 4, 21, tzinfo=timezone.utc)  # Midnight in Moscow.
END = START + timedelta(days=1)
MIN = timedelta(minutes=1)


@pytest.fixture
def queue(monkeypatch):
    monkeypatch.setattr(staff_analytics, "utcnow", lambda: END + 2 * timedelta(days=1))
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            starts = {A: START - timedelta(days=1), B: START - 30 * MIN}
            for account in starts:
                db.add(Account(id=account, name=account, token_env="TEST"))
            db.add(User(id=1, login="reader", display_name="Reader", role="employee",
                        password_hash="-", password_salt="-"))
            db.flush()
            for account, stamp in starts.items():
                db.add(ChatReadCoverageStart(account_id=account, started_at=stamp))
            accounts = {1: A, 2: B, 3: A, 4: B, 5: A, 6: B, 7: A, 8: A}
            for cid, account in accounts.items():
                db.add(Chat(id=cid, account_id=account, wb_chat_id="shared" if cid in (1, 2) else str(cid),
                            is_demo=cid == 5, unread=3 if cid in (1, 4, 5) else 0))
            db.flush()

            def interval(cid, opened, closed=None):
                db.add(ChatUnreadInterval(account_id=accounts[cid], chat_id=cid, opened_at=opened,
                                          closed_at=closed, reader_user_id=1 if closed else None))

            # A carried chat is read exactly at the lower bound, then re-enters twice.
            interval(1, START - 20 * MIN, START)
            interval(1, START + 2 * MIN, START + 3 * MIN)
            interval(1, START + 4 * MIN)
            interval(2, START + 5 * MIN, END)
            interval(3, starts[A], START + 10 * MIN)
            interval(4, END)
            interval(5, START + MIN)  # Demo data must not leak into any group.
            interval(6, starts[B], END + 60 * MIN)
            interval(7, START + 30 * MIN, START + 60 * MIN)
            interval(8, starts[A] + MIN, START - 60 * MIN)
            db.commit()
            yield db
    finally:
        engine.dispose()


def assert_records(queue, expected, *, accounts=(A, B), **window):
    for measure, ids in expected.items():
        result = staff_metrics(queue, accounts, measure=measure, **window)
        assert result["coverage"][f"{measure}_chats"] == result["total_items"] == len(ids), measure
        assert {row["chat_id"] for row in result["items"]} == ids, measure
        assert all(row["account_id"] in accounts for row in result["items"])


def test_moscow_day_distinguishes_unique_queue_reads_and_end_snapshot(queue):
    window = dict(date_from=DAY, date_to=DAY)
    stats = staff_metrics(queue, [A, B], **window)
    coverage = stats["coverage"]
    assert coverage["complete"] and coverage["percent"] == 60
    assert coverage["current_unread_chats"] == 2
    assert stats["totals"]["total"] == 0
    assert_records(queue, {
        "opening": {1, 3, 6}, "entered": {1, 2, 7}, "repeated": {1}, "baseline": set(),
        "unread": {1, 2, 3, 6, 7}, "read": {1, 3, 7}, "ending": {1, 2, 6},
    }, **window)
    assert_records(queue, {"entered": {2}, "read": set(), "ending": {2, 6}}, accounts=[B], **window)
    # The actual end and a read at that exact instant belong to different shifts.
    assert_records(queue, {"opening": {1, 2, 6}, "entered": {4}, "read": {2}, "ending": {1, 4, 6}},
                   shift_from=END, shift_to=END + MIN)


def test_partial_observation_distinguishes_seed_from_new_transition(queue):
    window = dict(shift_from=START - 45 * MIN, shift_to=START - 10 * MIN)
    coverage = staff_metrics(queue, [A, B], **window)["coverage"]
    assert not coverage["complete"] and coverage["percent"] is None
    assert coverage["opening_chats"] is None and coverage["repeated_chats"] is None
    assert_records(queue, {"baseline": {6}, "entered": {1}, "ending": {1, 3, 6},
                           "read": set(), "unread": {1, 3, 6}}, **window)
    # Selecting just A makes the same period fully observed.
    assert_records(queue, {"opening": {3}, "baseline": set(), "entered": {1}, "ending": {1, 3}},
                   accounts=[A], **window)
    assert staff_metrics(queue, [A], **window)["coverage"]["percent"] == 0


def test_polling_gap_is_distinct_from_local_read_coverage(queue):
    window = dict(shift_from=START, shift_to=START + 10 * MIN)
    for minutes, status in [(-10, "success"), (1, "success"), (3, "error"), (8, "success"), (20, "success")]:
        stamp = START + minutes * MIN
        queue.add(SyncLog(account_id=A, status=status, started_at=stamp, finished_at=stamp))
    queue.commit()
    data = staff_metrics(queue, [A, B], **window)["coverage"]
    assert data["complete"] and data["source_context"] == {"without_checks": 1, "longest_pause_seconds": 420}
    assert staff_metrics(queue, [A], **window)["coverage"]["source_context"]["without_checks"] == 0


def test_unbounded_period_and_unobserved_end_do_not_imply_zero_backlog(queue):
    all_time = staff_metrics(queue, [A, B])["coverage"]
    assert all_time["opening_chats"] is None and all_time["repeated_chats"] is None
    assert all_time["percent"] is None and not all_time["complete"]
    assert_records(queue, {"baseline": {3, 6}, "entered": {1, 2, 4, 7, 8}, "ending": {1, 4}})
    for stop in (START - 30 * MIN, START - timedelta(days=2)):
        old = staff_metrics(queue, [A, B], shift_from=stop - MIN, shift_to=stop)["coverage"]
        assert old["ending_chats"] is None and old["opening_chats"] is None
        assert old["percent"] is None and not old["complete"]
