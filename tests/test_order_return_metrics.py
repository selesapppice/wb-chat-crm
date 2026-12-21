"""Returned order positions and return events have independent date axes."""

from datetime import date, datetime
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.analytics_overview import Window, overview, overview_records
from app.database import Base
from app.models import Account, OfficialOrderFeedSnapshot, ReturnHistorySnapshot, ReturnSnapshot
from app.product_analytics import product_analytics


A, B = "zhelezoglo", "darashina"
ORDER_DAY = date(2026, 4, 1)
RETURN_DAY = date(2026, 5, 9)


@pytest.fixture
def db(two_synthetic_accounts):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(Account(id=key, name=key, token_env="TEST") for key in (A, B))
        session.flush()
        yield session
    engine.dispose()


def order(srid, status="buyout", article="100", account=A):
    return OfficialOrderFeedSnapshot(account_id=account, srid=srid, nm_id=article, status=status,
                                     created_at_wb="2026-03-31T21:20:00+00:00")


def event(sale_id, rid, article="100", account=A):
    return ReturnHistorySnapshot(account_id=account, sale_id=sale_id, rid=rid, nm_id=article,
                                 event_date=datetime(2026, 5, 9, 10), amount=5000)


def products(db, day=None, **filters):
    return product_analytics(db, period="day" if day else "all", anchor=day, page=1, page_size=30, **filters)


def measures(row):
    return tuple(row[k] for k in ("orders", "orders_returned", "returned_orders_pct", "history_returns"))


def test_order_date_and_event_date_have_independent_counts_and_drilldowns(db):
    db.add_all([
        order("both", "return"), order("damaged", "returnDefective"), order("history-only"),
        order("claim-only"), order("cancelled", "cancel", "200"), order("history-only", account=B),
        event("R1", "both"), event("R2", "history-only"), event("R3", "history-only"),
        event("R1", "missing-order", account=B),
        ReturnSnapshot(account_id=A, request_number="approved", rid="claim-only", source="official",
                       raw_json='{"srid":"claim-only","nm_id":100,"dt":"2026-04-01","status":2}'),
    ])
    db.commit()
    span = Window(ORDER_DAY, ORDER_DAY)
    summary = overview(db, [A, B], span)["values"]
    assert measures(summary) == (6, 3, 50.0, 0)
    assert summary["orders_with_claim"] == 1
    assert measures(overview(db, [A, B], Window(RETURN_DAY, RETURN_DAY))["values"]) == (0, 0, None, 4)
    assert measures(overview(db, [A, B], Window(None, None))["values"]) == (6, 3, 50.0, 4)
    for key in ("orders_returned", "returned_orders_pct"):
        part = overview_records(db, [A, B], span, key, 1, 10)
        assert part["total"] == 3
        assert {r["source_id"] for r in part["items"]} == {"both", "damaged", "history-only"}
        for row in part["items"]:
            assert row["date"] == ORDER_DAY
            assert parse_qs(urlsplit(row["href"]).query) == {
                "section": ["orders"], "account_id": [A], "srid": [row["source_id"]]}
    history = overview_records(db, [A, B], Window(RETURN_DAY, RETURN_DAY), "history_returns", 1, 10)
    assert history["total"] == 4
    assert {(r["account"], r["source_id"]) for r in history["items"]} == {
        (A, "R1"), (A, "R2"), (A, "R3"), (B, "R1")}
    assert overview_records(db, [A], span, "history_returns", 1, 10)["total"] == 0

    result = products(db)
    assert measures(result["totals"]) == (6, 3, 50.0, 4)
    assert result["totals"]["return_rate_pct"] is None
    assert result["totals"]["refund_amount_kopecks"] == result["totals"]["expense_amount_kopecks"] == 0
    assert {(r["account_id"], r["article"]): measures(r) for r in result["by_product"]} == {
        (A, "100"): (4, 3, 75.0, 3), (A, "200"): (1, 0, 0.0, 0), (B, "100"): (1, 0, 0.0, 1)}
    assert [measures(r) for r in result["by_day"]] == [(6, 3, 50.0, 0), (0, 0, None, 4)]
    assert measures(products(db, ORDER_DAY)["totals"]) == measures(summary)
    assert measures(products(db, RETURN_DAY, account_id=A, article="100")["totals"]) == (0, 0, None, 3)


def test_history_link_requires_cabinet_exact_id_and_both_articles(db):
    db.add_all([
        order("one"), order("two"), order("three", article=None), order("four"), order("a_b"), order("six"),
        event("R1", "one", account=B), event("R2", "two", "200"), event("R3", "three"),
        event("R4", "four", None), event("R5", "a%b"), event("S-sale", "six"),
    ])
    db.commit()
    for row in (overview(db, [A], Window(None, None))["values"], products(db, account_id=A)["totals"]):
        assert measures(row) == (6, 0, 0.0, 4)
    assert measures(products(db, account_id=B)["totals"]) == (0, 0, None, 1)
    assert overview_records(db, [A, B], Window(None, None), "returned_orders_pct", 1, 10)["total"] == 0


def test_percent_uses_all_loaded_positions_and_rounds_once(db):
    db.add_all([order("returned", "return"), order("waiting", "created", "200"), order("sold", account=B)])
    db.commit()
    result = products(db, ORDER_DAY)
    assert measures(result["totals"]) == (3, 1, 33.3, 0)
    assert measures(overview(db, [A, B], Window(ORDER_DAY, ORDER_DAY))["values"]) == (3, 1, 33.3, 0)
    for group in ("by_account", "by_category"):
        assert {r["account_id"]: r["returned_orders_pct"] for r in result[group]} == {A: 50.0, B: 0.0}
    assert measures(products(db, article="missing")["totals"]) == (0, 0, None, 0)


def test_history_focus_respects_cabinet_without_changing_period_or_payouts(db):
    from app.finance_analytics import finance_analytics

    late = event("R+1", "ord")
    late.raw_json = '{"date":"2026-05-08T23:48:00"}'
    revised = event("R-2", "unconfirmed")
    revised.raw_json = '{"lastChangeDate":"2026-05-09T00:05:00Z"}'
    db.add_all([late, revised, event("R+1", "ord", article="200", account=B)])
    db.commit()
    day = date(2026, 5, 8)
    assert products(db, day, account_id=A)["totals"]["history_returns"] == 1
    assert products(db, RETURN_DAY, account_id=A)["totals"]["history_returns"] == 0
    assert products(db, account_id=A)["undated"]["history_returns"] == 1
    link = overview_records(db, [A], Window(day, day), "history_returns", 1, 20)["items"][0]["href"]
    assert parse_qs(urlsplit(link).query)["sale_id"] == ["R+1"]
    data = finance_analytics(db, A, period="day", anchor=RETURN_DAY, sale_id="R+1")
    assert data["focused_return"]["article"] == "100" and data["focused_return"]["day"] == "2026-05-08"
    assert data["totals"]["wb_history_count"] == data["totals"]["amount_kopecks"] == 0
    assert finance_analytics(db, B, sale_id="R-2")["focused_return"] is None
    assert finance_analytics(db, "all", sale_id="R+1")["focused_return"] is None
