"""An employee label alone is not proof of a later review for the same product."""

from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.database import Base
from app.models import Account, Chat, ManagerReport, ReviewSnapshot
from app.reporting import EditReport, edit_report, report_summary


ACCOUNT, OTHER = "zhelezoglo", "darashina"
AT = datetime(2026, 12, 3, 8)
LATER = AT + timedelta(hours=2)
ORIGINAL = "low/1 + A"
NEW = "new/2 + B"


@pytest.fixture
def db(two_synthetic_accounts):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            session.add_all(Account(id=key, name=key, token_env="TEST") for key in (ACCOUNT, OTHER))
            session.flush()
            review(session, ORIGINAL, rating=1, published=AT)
            session.commit()
            yield session
    finally:
        engine.dispose()


def review(db, key, *, account=ACCOUNT, article="100", rating=5, published=LATER, status="visible"):
    seen = (published or LATER) + timedelta(minutes=1)
    db.add(ReviewSnapshot(account_id=account, feedback_id=key, nm_id=article, rating=rating,
                          status_code=status, status_explicit=True, status_observed_at=seen,
                          first_seen_at=seen, last_seen_at=seen, review_created_at=published))


def report(db, cid=1, *, original=ORIGINAL, replacement=NEW, status="complete"):
    db.add(Chat(id=cid, account_id=ACCOUNT, wb_chat_id=f"dialog-{cid}", article="100"))
    db.flush()
    row = ManagerReport(id=cid, chat_id=cid, account_id=ACCOUNT, employee_name="Менеджер",
                        nm_id="100", report_date=AT.date(), review_feedback_id=original,
                        replacement_feedback_id=replacement, negative_result="generated", status=status,
                        updated_at=LATER + timedelta(minutes=10 + cid))
    db.add(row)
    return row


def records(db, group, page=1):
    result = report_summary(db, account_id=ACCOUNT, negative_group=group, negative_page=page)
    assert result["page"] == page and result["page_size"] == 20
    return result


def test_edit_saves_replacement_but_only_manual_completion_counts(db):
    review(db, NEW)
    report(db, replacement=None, status="draft")
    db.commit()
    request = Request({"type": "http", "method": "GET", "scheme": "http", "path": "/",
                       "server": ("testserver", 80), "headers": []})
    body = EditReport(account_id=ACCOUNT, negative_result="generated", replacement_feedback_id=NEW)
    edit_report(1, body, request, db)
    db.expire_all()
    assert db.get(ManagerReport, 1).replacement_feedback_id == NEW
    assert records(db, "covered")["total"] == 0
    assert records(db, "remaining")["total"] == 1
    edit_report(1, EditReport(account_id=ACCOUNT, status="complete"), request, db)
    result = report_summary(db, account_id=ACCOUNT)
    assert result["completed"] == result["reviews"]["covered_negative_reported"] == 1
    summary = result["negative_summary"]
    assert [summary[k] for k in ("all", "handled", "covered", "remaining", "percent")] == [1, 1, 1, 0, 100]
    for group in ("all", "handled", "covered"):
        data = records(db, group)
        assert data["total"] == 1
        item, = data["items"]
        assert item["feedback_id"] == ORIGINAL
        assert item["counts_as_final"] and item["replacement_verified"]
        for field, key in (("review_href", ORIGINAL), ("replacement_href", NEW)):
            query = parse_qs(urlsplit(item[field]).query)
            assert query["account_id"] == [ACCOUNT] and query["feedback_id"] == [key]
        report_query = parse_qs(urlsplit(item["report_href"]).query)
        assert report_query["account_id"] == [ACCOUNT] and report_query["report_id"] == ["1"]
    assert records(db, "remaining")["total"] == 0


@pytest.mark.parametrize(("replacement", "options"), [
    (None, {}), (ORIGINAL, {}), ("unknown", {}), (NEW, {"account": OTHER}),
    (NEW, {"rating": 2}), (NEW, {"status": "unpublished"}), (NEW, {"article": "101"}), (NEW, {"article": None}),
    (NEW, {"published": AT}), (NEW, {"published": AT - timedelta(seconds=1)}),
    (NEW, {"published": None}), (NEW, {"status": "temporarily_hidden"}),
])
def test_unverified_or_mismatched_replacement_cannot_cover_original(db, replacement, options):
    # Keep a plausible alternative in the database to rule out fallback by SKU or date.
    review(db, NEW, **options)
    review(db, "unlinked")
    report(db, replacement=replacement)
    db.commit()
    summary = report_summary(db, account_id=ACCOUNT)
    assert summary["negative_summary"]["covered"] == summary["reviews"]["covered_negative_reported"] == 0
    assert summary["negative_summary"]["remaining"] == (2 if options.get("rating") == 2 else 1)
    assert records(db, "covered")["total"] == 0
    item, = [r for r in records(db, "remaining")["items"] if r["feedback_id"] == ORIGINAL]
    assert item["feedback_id"] == ORIGINAL and not item["counts_as_final"]
    assert not item["replacement_verified"] and item["replacement_note"]


def test_repeated_reports_and_reused_replacement_never_double_count(db):
    review(db, "second-low", rating=2, published=AT + timedelta(minutes=2))
    review(db, NEW)
    report(db)
    report(db, 2)
    report(db, 3, original="second-low")
    db.commit()
    summary = report_summary(db, account_id=ACCOUNT)["negative_summary"]
    assert summary["all"] == 2
    assert summary["covered"] == 0  # Conflict requires explicit correction.
    assert summary["covered"] + summary["remaining"] == 2
    assert records(db, "covered")["total"] == summary["covered"]
    items = records(db, "all")["items"]
    assert len(items) == 2 and {r["feedback_id"] for r in items} == {ORIGINAL, "second-low"}
    assert sum(bool(r["counts_as_final"]) for r in items) == summary["covered"]


def test_proof_does_not_cross_midnight_and_matches_staff_and_excel(db):
    import json
    from io import BytesIO
    from zipfile import ZipFile
    from app.models import ManagerReportRevision
    from app.negative_events import backfill_negative_events
    from app.report_export import report_excel
    from app.report_filters import ReportFilters
    from app.staff_work import confirmed_work
    review(db, NEW)
    report(db)
    db.flush()
    backfill_negative_events(db)
    for at, fields in [(LATER, dict(status="complete", negative_result="generated", review_feedback_id=ORIGINAL)),
                       (AT.replace(hour=21), dict(replacement_feedback_id=NEW))]:
        db.add(ManagerReportRevision(account_id=ACCOUNT, report_id=1, event="report_edited", created_at=at,
               changes_json=json.dumps({k: {"after": v} for k, v in fields.items()})))
    db.commit()
    request = Request({"type": "http", "method": "GET", "scheme": "http", "path": "/",
                       "server": ("testserver", 80), "headers": []})
    for n in (0, 1):
        until = AT.date() + timedelta(days=n)
        summary = report_summary(db, ACCOUNT, AT.date(), until)
        assert summary["negative_summary"]["covered"] == n
        assert summary["negative_trend"][0]["covered_reported"] == n
        from datetime import timezone
        end = AT.replace(hour=21, tzinfo=timezone.utc) + timedelta(days=n)
        assert len(confirmed_work(db, [ACCOUNT], end=end).covered) == n
        book = report_excel(request, db, ReportFilters(account_id=ACCOUNT, date_to=until))
        with ZipFile(BytesIO(book.body)) as archive:
            assert (NEW.encode() in archive.read("xl/worksheets/sheet1.xml")) == bool(n)


def test_paging_does_not_change_coverage_or_repeat_equal_time_reviews(db):
    for i in range(20):
        review(db, f"low-{i:02d}", rating=2, published=AT)
    review(db, NEW)
    report(db)
    db.commit()
    first, second = records(db, "all"), records(db, "all", 2)
    assert first["total"] == second["total"] == 21
    assert len(first["items"]) == 20 and len(second["items"]) == 1
    assert len({r["feedback_id"] for r in first["items"] + second["items"]}) == 21
    assert records(db, "remaining")["total"] == 20
    assert records(db, "covered")["total"] == 1
