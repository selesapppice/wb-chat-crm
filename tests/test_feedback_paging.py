"""Offline traversal of both WB state lists, using a fresh SQLite file and a local reader."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import Column, MetaData, String, Table, create_engine, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import sessionmaker

from app import feedback_paging as paging
from app.models import Account, SyncState


START = datetime(2026, 12, 1, 15, tzinfo=timezone.utc)
metadata = MetaData()
items = Table("test_items", metadata, Column("account", String, primary_key=True),
              Column("source", String, primary_key=True), Column("item", String, primary_key=True),
              Column("text", String))


@pytest.fixture
def sessions(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'pages.db'}")
    Account.__table__.create(engine)
    SyncState.__table__.create(engine)
    metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as db:
        db.add_all([Account(id=k, name=k, token_env="TEST") for k in ("first", "second")])
    yield factory
    engine.dispose()


def row(key, time=START):
    return {"id": key, "text": key, "createdDate": time.isoformat()}


class LocalList:
    def __init__(self, unanswered=(), answered=()):
        self.data = [list(unanswered), list(answered)]
        self.calls = []

    async def fetch(self, **args):
        self.calls.append(args)
        floor, end = args["date_from"], args["date_to"]
        rows = self.data[int(args["answered"])]
        timestamp = lambda r: datetime.fromisoformat(r["createdDate"]).timestamp()
        selected = sorted((r for r in rows if (floor is None or timestamp(r) >= floor)
                           and (end is None or timestamp(r) <= end)), key=timestamp, reverse=True)
        return selected[args["skip"]:args["skip"] + args["take"]]


def projection(account="first", source="feedbacks"):
    def apply(db, rows, _answered):
        changed = False
        for r in rows:
            statement = insert(items).values(account=account, source=source, item=r["id"], text=r["text"])
            result = db.execute(statement.on_conflict_do_update(index_elements=["account", "source", "item"],
                                set_={"text": r["text"]}, where=items.c.text != r["text"]))
            changed |= bool(result.rowcount)
        return changed
    return apply


def run(sessions, fetch, *, account="first", source="feedbacks", apply=None, size=3, budget=4, now=START):
    with sessions() as db:
        return asyncio.run(paging.sync_feedback_pages(db, account, source, fetch, apply or projection(account, source),
                                                       page_size=size, page_budget=budget, now=now))


def state(sessions, account="first", source="feedbacks"):
    with sessions() as db:
        return db.scalar(select(SyncState).where(SyncState.account_id == account, SyncState.source == source))


def keys(sessions, account="first", source="feedbacks"):
    with sessions() as db:
        return set(db.scalars(select(items.c.item).where(items.c.account == account, items.c.source == source)))


def finish(sessions, wb, **kwargs):
    for _ in range(120):
        result = run(sessions, wb.fetch, **kwargs)
        assert "error" not in result
        if not result.get("partial"):
            return
    pytest.fail("The test list never completed")


@pytest.mark.parametrize("source", ["feedbacks", "questions"])
def test_single_request_budget_reopens_database_and_refreshes_both_heads(sessions, source):
    incoming = [row(f"a{i}", START - timedelta(seconds=i // 3, milliseconds=20)) for i in range(14)]
    answered = [row(f"b{i}", START - timedelta(seconds=i * 4)) for i in range(10)]
    wb = LocalList(incoming, answered)
    first = run(sessions, wb.fetch, source=source, size=3, budget=1)
    assert first == {source: 3, "changed": True, "partial": True}
    progress = paging.paging_progress(state(sessions, source=source).cursor)
    assert progress["history_pending"] and progress["pages_read"] == 1
    assert progress["last_page_count"] == 3 and progress["last_page_changed"] is True
    other = run(sessions, LocalList().fetch, account="second", source=source)
    assert other == {source: 0, "changed": False}
    assert paging.paging_progress(state(sessions, source=source).cursor) == progress
    for _ in range(3):
        run(sessions, wb.fetch, source=source, size=3, budget=1)
    assert [(r["answered"], r["date_to"] is None) for r in wb.calls] == [
        (False, True), (True, True), (False, False), (True, False)]
    # More recent entries arrive during a pause; their addition cannot shift the older date-bounded pages.
    wb.data[0].insert(0, row("new", START + timedelta(minutes=45)))
    finish(sessions, wb, source=source, size=3, budget=1, now=START + timedelta(hours=1))
    assert keys(sessions, source=source) == {r["id"] for r in incoming + answered} | {"new"}
    assert not keys(sessions, account="second", source=source)
    final = state(sessions, source=source)
    assert final.status == "success" and final.last_success_at
    assert paging.paging_progress(final.cursor)["history_pending"] is False
    assert all(r["take"] == 3 for r in wb.calls)


def test_transfer_between_lists_counts_one_item_but_projects_both_pages(sessions):
    wb = LocalList([row("moved")], [dict(row("moved"), text="updated")])
    assert run(sessions, wb.fetch) == {"feedbacks": 1, "changed": True}
    with sessions() as db:
        assert db.scalar(select(items.c.text)) == "updated"


def test_success_before_failure_is_durable_and_error_does_not_expose_wb_body(sessions):
    wb = LocalList([row("saved")], [row("waiting")])

    class FailedRead(Exception):
        status_code = 429

    async def fail_second(**args):
        if args["answered"]:
            raise FailedRead("TOKEN and private body from WB")
        return await wb.fetch(**args)

    result = run(sessions, fail_second, now=START)
    assert result["feedbacks"] == 1 and result["changed"] and result["partial"] and "429" in result["error"]
    failed = state(sessions)
    assert keys(sessions) == {"saved"}
    assert failed.last_success_at is None and failed.status == "error" and "TOKEN" not in failed.last_error
    progress = paging.paging_progress(failed.cursor)
    assert progress["last_page_at"] == START.isoformat() and progress["pages_read"] == 1
    assert progress["last_page_count"] == 1 and progress["last_page_changed"] is True
    retry = START + timedelta(minutes=20)
    finish(sessions, wb, now=retry)
    done = state(sessions)
    assert keys(sessions) == {"saved", "waiting"}
    assert done.last_success_at == retry.replace(tzinfo=None) and done.last_error is None


@pytest.mark.parametrize("invalid", [None, [{}], [{"id": ""}], [{"id": "dup"}, {"id": "dup"}], {"data": {}}])
def test_invalid_or_partial_wire_result_never_completes(sessions, invalid):
    async def fetch(**_):
        return invalid

    result = run(sessions, fetch)
    assert "error" in result and result["feedbacks"] == 0
    failed = state(sessions)
    assert failed.status == "error" and failed.last_success_at is None
    assert paging.paging_progress(failed.cursor)["pages_read"] == 0


def test_projection_and_checkpoint_rollback_together(sessions):
    initial = LocalList([row("good")], [row("bad-first-try")])

    def project(db, rows, answered):
        changed = projection()(db, rows, answered)
        if answered:
            raise ValueError("private text")
        return changed

    result = run(sessions, initial.fetch, apply=project)
    assert result["feedbacks"] == 1 and "private" not in result["error"] and keys(sessions) == {"good"}
    finish(sessions, initial)
    assert keys(sessions) == {"good", "bad-first-try"}


@pytest.mark.parametrize("http_status", [401, 403, 429])
def test_single_request_after_access_pause_retries_failed_page_before_another_head(sessions, http_status):
    wb = LocalList([row(str(i), START - timedelta(minutes=i)) for i in range(10)])
    for _ in range(2):
        run(sessions, wb.fetch, size=3, budget=1)
    failed_request = {}

    class AccessPause(Exception):
        status_code = http_status

    async def unavailable(**args):
        failed_request.update(args)
        raise AccessPause("test-CREDENTIAL")

    outage = START + timedelta(minutes=10)
    failure = run(sessions, unavailable, size=3, budget=1, now=outage)
    assert str(http_status) in failure["error"] and failed_request["date_to"] is not None
    recovery = outage + timedelta(days=1)
    success = run(sessions, wb.fetch, size=3, budget=1, now=recovery)
    assert wb.calls[-1] == failed_request and "error" not in success
    live = state(sessions)
    assert live.status == "running" and live.last_error is None and live.last_sync_at == recovery.replace(tzinfo=None)


@pytest.mark.parametrize("source", ["questions", "feedbacks"])
def test_overfull_timestamp_group_keeps_checkpoint_at_documented_depth(sessions, monkeypatch, source):
    monkeypatch.setattr(paging, "_QUESTION_WINDOW", 7)
    monkeypatch.setattr(paging, "_FEEDBACK_MAX_SKIP", 5)
    wb = LocalList([row(str(i)) for i in range(20)], [row("other")])
    for _ in range(14):
        run(sessions, wb.fetch, source=source, size=3, budget=1)
        progress = paging.paging_progress(state(sessions, source=source).cursor)
        if progress["history_blocked"]:
            break
    assert progress["history_pending"] and progress["history_blocked"], (state(sessions, source=source).cursor, wb.calls)
    assert "глубина" in progress["blocked_reason"]
    assert "other" in keys(sessions, source=source) and state(sessions, source=source).last_success_at is None
    assert all(r["skip"] + r["take"] <= 7 if source == "questions" else r["skip"] <= 5 for r in wb.calls)
    assert len(state(sessions, source=source).cursor) <= 500
    wb.data[0] = wb.data[0][:4]
    finish(sessions, wb, source=source, now=START + timedelta(days=2))
    assert state(sessions, source=source).status == "success"


def test_changed_boundary_during_pause_is_not_reported_as_exhausted(sessions):
    wb = LocalList([row(str(i)) for i in range(6)])
    for _ in range(12):
        run(sessions, wb.fetch, size=3, budget=1)
        cursor = paging._Pass.load(state(sessions).cursor)
        if cursor and cursor.lanes[0].skip:
            break
    # All rows leave the unanswered list before its offset page; an empty page alone is misleading.
    wb.data[0] = []
    for _ in range(4):
        run(sessions, wb.fetch, size=3, budget=1)
    progress = paging.paging_progress(state(sessions).cursor)
    assert progress["history_blocked"] and "изменился" in progress["blocked_reason"]
    assert progress["blocked_groups"][0]["answered"] is False
    before = len(wb.calls)
    finish(sessions, wb, now=START + timedelta(minutes=6))
    assert any(r["skip"] == 0 and r["date_to"] is not None for r in wb.calls[before:])


def test_real_question_window_surpassed_with_older_date_windows(sessions):
    wb = LocalList([row(f"q{i}", START - timedelta(seconds=5 * i)) for i in range(10_023)])

    def bulk(db, rows, _answered):
        if not rows:
            return False
        values = [dict(account="first", source="questions", item=r["id"], text=r["text"]) for r in rows]
        return db.execute(insert(items).on_conflict_do_nothing(), values).rowcount > 0

    finish(sessions, wb, source="questions", size=1200, budget=4, apply=bulk)
    assert keys(sessions, source="questions") == {r["id"] for r in wb.data[0]}
    assert all(r["take"] + r["skip"] <= 10_000 for r in wb.calls)
    ends = [r["date_to"] for r in wb.calls if r["date_to"] is not None]
    assert len(set(ends)) >= 8 and ends == sorted(ends, reverse=True)


def test_undated_full_pages_use_offsets_without_guessing_creation_date(sessions):
    calls = []
    rows = [{"id": str(i), "text": str(i)} for i in range(8)]

    async def read(**args):
        calls.append(args)
        if args["answered"]:
            return []
        return rows[args["skip"]:args["skip"] + args["take"]]

    for _ in range(10):
        if not run(sessions, read, size=3).get("partial"):
            break
    assert state(sessions).status == "success" and keys(sessions) == {r["id"] for r in rows}
    assert max(r["skip"] for r in calls) >= 6
    assert all(r["date_from"] is None and r["date_to"] is None for r in calls)


def test_incremental_after_pause_reads_all_new_pages_and_periodically_rechecks_old_rows(sessions):
    old = [row(f"old{i}", START - timedelta(days=20, seconds=i * 5)) for i in range(25)]
    wb = LocalList(old)
    finish(sessions, wb, size=5)
    baseline = state(sessions)
    assert paging.paging_progress(baseline.cursor)["mode"] == "full"
    wb.data[0][-1]["text"] = "old row changed"
    new = [row(f"new{i}", START + timedelta(days=1, minutes=i)) for i in range(15)]
    wb.data[0].extend(new)
    wb.calls.clear()
    later = START + timedelta(days=4)
    finish(sessions, wb, size=5, now=later)
    bounded = [r for r in wb.calls if r["date_to"] is not None]
    assert bounded and all(r["date_from"] == int((START - timedelta(days=2)).timestamp()) for r in bounded)
    assert keys(sessions) == {r["id"] for r in old + new}
    snapshot = paging.paging_progress(state(sessions).cursor)
    assert snapshot["mode"] == "incremental" and snapshot["last_full_at"] == START.isoformat()
    with sessions() as db:
        assert db.scalar(select(items.c.text).where(items.c.item == "old24")) == "old24"
    wb.calls.clear()
    finish(sessions, wb, size=5, now=START + timedelta(days=8))
    assert all(r["date_from"] is None for r in wb.calls)
    with sessions() as db:
        assert db.scalar(select(items.c.text).where(items.c.item == "old24")) == "old row changed"


def test_concurrent_reader_cannot_rewind_or_project_its_outdated_page(sessions):
    wb = LocalList([row("winner")])

    async def outer(**_):
        with sessions() as db:
            nested = await paging.sync_feedback_pages(db, "first", "feedbacks", wb.fetch, projection(),
                                                       page_size=3, page_budget=1, now=START)
            assert nested["feedbacks"] == 1
        return [row("outdated")]

    result = run(sessions, outer)
    assert result["skipped"] == "concurrent" and keys(sessions) == {"winner"}
    assert paging.paging_progress(state(sessions).cursor)["pages_read"] == 1


def test_unknown_legacy_checkpoint_restarts_safely(sessions):
    with sessions.begin() as db:
        db.add(SyncState(account_id="first", source="questions", cursor="old-format", status="partial"))
    assert paging.paging_progress("old-format")["history_pending"]
    wb = LocalList([row("question")])
    finish(sessions, wb, source="questions")
    assert len(wb.calls) == 2 and paging.paging_progress(state(sessions, source="questions").cursor)["mode"] == "full"
