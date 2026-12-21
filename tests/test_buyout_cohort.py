"""A later return belongs to the buyout cohort, never to an unrelated order."""
from datetime import date

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.analytics_overview import Window, overview, overview_records
from app.buyout_cohort import buyout_cohort
from app.database import Base
from app.models import Account, OfficialOrderFeedSnapshot, ReturnHistorySnapshot, ReturnSnapshot, SalesReportOperation
from app.product_analytics import product_analytics

A, B = "zhelezoglo", "darashina"
DAY, LATER = date(2026, 4, 1), date(2026, 5, 9)


@pytest.fixture
def db(two_synthetic_accounts):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(Account(id=x, name=x, token_env="TEST") for x in (A, B))
        session.flush()
        yield session
    engine.dispose()


def line(key, rid, *, account=A, article="100", operation="sale", day=DAY, report="77"):
    return SalesReportOperation(account_id=account, report_id=report, rrd_id=str(key), rid=rid, nm_id=article,
                                operation=operation, event_date=day, order_date=date(2026, 3, 10))


def metrics(db, **kwargs):
    return product_analytics(db, period="day", anchor=DAY, page=1, page_size=30, **kwargs)


def values(row):
    return row["buyouts"], row["buyouts_returned"], row["return_rate_pct"]


def test_cohort_late_returns_dedup_and_exact_identity(db):
    db.add_all([
        line(1, "returned"), line(1, "returned", report=""), line(2, "returned", report="88"),
        line(3, "kept"), line(4, "claim-only"), line(5, "returned", account=B),
        line(6, "other", article="200"),
        line(7, "returned", operation="return", day=LATER),
        line(8, "returned", operation="return", day=LATER, report="88"),
        line(9, "kept", operation="return", day=LATER, article="200"),
        line(10, "old", day=date(2026, 3, 1)), line(11, "old", operation="return", day=LATER),
        ReturnHistorySnapshot(account_id=A, sale_id="R1", rid="other", nm_id="200", raw_json='{"date":"2026-05-09"}'),
        ReturnSnapshot(account_id=A, request_number="approved", rid="claim-only", source="official",
                       raw_json='{"srid":"claim-only","nm_id":100,"dt":"2026-04-01","status":2}'),
        OfficialOrderFeedSnapshot(account_id=A, srid="pending", nm_id="100", status="created", created_at_wb="2026-04-01"),
    ])
    db.commit()
    result = metrics(db)
    assert values(result["totals"]) == (5, 2, 40.0)
    assert values(overview(db, [A, B], Window(DAY, DAY))["values"]) == (5, 2, 40.0)
    assert {(r["account_id"], r["article"]): values(r) for r in result["by_product"]} == {
        (A, "100"): (3, 1, 33.33), (A, "200"): (1, 1, 100), (B, "100"): (1, 0, 0)}
    assert values(metrics(db, account_id=A, article="100")["totals"]) == (3, 1, 33.33)
    # Overview retains its existing one-decimal convention.
    assert overview(db, [A], Window(DAY, DAY))["values"]["return_rate_pct"] == 50
    records = overview_records(db, [A, B], Window(DAY, DAY), "return_rate_pct", 1, 10)
    assert records["total"] == 2
    assert {r["source_id"] for r in records["items"]} == {"returned", "other"}
    assert all(r["date"] == DAY and r["href"] is None for r in records["items"])
    source = metrics(db, source_kind="buyout")["sources"]
    assert source["total"] == 5
    assert sum(x["returned"] for x in source["items"]) == 2
    assert result["totals"]["refund_amount_kopecks"] == 0
    # Return month itself does not move purchases to another cohort.
    assert values(overview(db, [A, B], Window(LATER, LATER))["values"]) == (0, 0, None)


def test_undated_ambiguous_future_sales_and_unrelated_returns_are_excluded(db):
    db.add_all([
        line(1, "undated", day=None), line(2, "ambiguous"), line(3, "ambiguous", day=LATER),
        line(4, "wrong-sku"), line(5, "wrong-sku", article="200"),
        line(6, "future-sale", day=date(2099, 1, 1)), line(7, "valid"),
        line(8, "valid", operation="return", day=date(2099, 1, 2)),
        line(9, "valid", operation="return", day=date(2026, 3, 1)),
        line(10, "valid", operation="return", day=LATER, account=B),
        line(11, "valid", operation="return", day=LATER, article="200"),
        line(12, "valid-other"), line(13, "valid_other", operation="return", day=LATER),
    ])
    db.commit()
    cohort = list(buyout_cohort(db, [A], today=LATER))
    assert {r.rid for r in cohort} == {"valid", "valid-other"}
    assert all(r.evidence is None for r in cohort)
    assert values(metrics(db, account_id=A)["totals"]) == (2, 0, 0)
    assert values(metrics(db, account_id=B)["totals"]) == (0, 0, None)


def test_return_status_and_undated_confirmed_return_are_current_evidence(db):
    db.add_all([
        line(1, "status"), line(2, "undated-return"),
        line(3, "undated-return", operation="return", day=None),
        OfficialOrderFeedSnapshot(account_id=A, srid="status", nm_id="100", status="return",
                                  updated_at_wb="2026-05-08T22:00:00Z"),
    ])
    db.commit()
    before = list(buyout_cohort(db, [A], today=DAY))
    assert sum(bool(r.evidence) for r in before) == 1
    assert sum(bool(r.evidence) for r in buyout_cohort(db, [A], today=LATER)) == 2


def test_cohort_cache_is_invalidated_only_by_its_own_sources(db, monkeypatch):
    from datetime import datetime
    import app.buyout_cohort as module
    from app.models import Chat
    calls = []
    original = module._buyout_cohort
    monkeypatch.setattr(module, "_buyout_cohort", lambda *args: calls.append(1) or original(*args))
    db.add(line(1, "kept"))
    db.commit()
    assert [r.evidence for r in buyout_cohort(db, [A], today=LATER)] == [None]
    # New chats and messages do not touch sales, return history or the order feed.
    db.add(Chat(account_id=A, wb_chat_id="c1", buyer_name="x", updated_at=datetime(2026, 5, 9, 12)))
    db.commit()
    list(buyout_cohort(db, [A], today=LATER))
    assert len(calls) == 1
    db.add(ReturnHistorySnapshot(account_id=A, sale_id="R1", rid="kept", nm_id="100", raw_json='{"date":"2026-05-09"}'))
    db.commit()
    assert [r.evidence for r in buyout_cohort(db, [A], today=LATER)] == ["История возвратов WB"]
    assert len(calls) == 2
