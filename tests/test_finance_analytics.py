"""Financial reconciliation over synthetic reports and WB claims, without external I/O."""
from datetime import date, datetime, timedelta, timezone
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.finance_analytics import finance_analytics
from app.models import Account, Chat, ManagerReport, ManagerReportOperation, ReturnSnapshot, SalesReportOperation, InternalWbAccountBinding
from app.sales_report import save_sales_page


A, B = "zhelezoglo", "darashina"
DAY = date(2026, 12, 5)
PERIOD = {"period": "custom", "date_from": DAY, "date_to": DAY}
SHARED = "WB/23 +%_"
PHONE = "+79990001234"
PRIVATE = "private-fixture-text"


@pytest.fixture
def db(two_synthetic_accounts):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            session.add_all(Account(id=key, name=key, token_env="TEST") for key in (A, B))
            session.flush()
            for rid, cabinet, sku in [(1, A, "100"), (2, B, "100"), (3, A, "200"), (4, A, "100")]:
                session.add(Chat(id=rid, account_id=cabinet, wb_chat_id=f"chat-{rid}", article=sku,
                                 product=f"Товар {sku}", preview=PRIVATE))
                session.flush()
                session.add(ManagerReport(id=rid, account_id=cabinet, chat_id=rid, status="complete",
                                          report_date=DAY - timedelta(days=60), nm_id=sku,
                                          product_name=f"Товар {sku}", amount_kopecks=999999,
                                          comment=PRIVATE, return_phone=PHONE))
            session.commit()
            yield session
    finally:
        engine.dispose()


def claim(db, number, account=A, sku="100", stamp="2026-12-05T10:00:00+03:00"):
    raw = {"id": number, "nm_id": int(sku), "dt": stamp, "status": 2, "price": 777777,
           "currency_code": "643", "userComment": PRIVATE, "token": "fixture-secret"}
    db.add(ReturnSnapshot(account_id=account, request_number=number, source="official", raw_json=json.dumps(raw)))


def operation(db, oid, report_id, code, amount, number=None, *, day=DAY, voided=False):
    db.add(ManagerReportOperation(id=oid, account_id=B if report_id == 2 else A, report_id=report_id,
                                  operation_type=code, operation_date=day, amount_kopecks=amount,
                                  client_key=f"fixture-key-{oid}", return_request_number=number,
                                  return_phone=PHONE if code == "outside_lk" else None, purpose=PRIVATE,
                                  voided_at=datetime(2026, 12, 5, 19) if voided else None))


def query(db, account_id=A, group="all", page=1, page_size=20, **filters):
    result = finance_analytics(db, account_id=account_id, group=group, page=page, page_size=page_size, **filters)
    assert result["group"] == group and (result["page"], result["page_size"]) == (page, page_size)
    encoded = json.dumps(result, default=str, ensure_ascii=False)
    for secret in (PRIVATE, PHONE, "fixture-secret", "fixture-key-"):
        assert secret not in encoded
    return result


def ids(data):
    return {item["operation_id"] for item in data["items"]}


def test_wb_sales_returns_are_separate_and_grouped_by_currency(db):
    db.add_all([
        SalesReportOperation(account_id=A, rrd_id="101", rid="rid-1", nm_id="100",
                             operation="return", event_date=DAY, amount="12.30", currency="RUB"),
        SalesReportOperation(account_id=A, rrd_id="102", rid="rid-2", nm_id="100",
                             operation="return", event_date=DAY, amount="2.50", currency="BYN"),
        SalesReportOperation(account_id=B, rrd_id="103", rid="rid-3", nm_id="100",
                             operation="return", event_date=DAY, amount="99.00", currency="RUB"),
    ])
    db.commit()
    result = query(db, group="wb_sales", **PERIOD)
    assert result["total"] == result["totals"]["wb_sales_count"] == 2
    assert result["totals"]["amount_kopecks"] == 0
    assert result["totals"]["wb_sales_amounts"] == [
        {"currency": "BYN", "amount": "2.50"}, {"currency": "RUB", "amount": "12.30"}]
    assert {row["rrd_id"] for row in result["items"]} == {"101", "102"}


def test_imported_return_without_chat_is_in_cabinet_finances(db):
    db.add(InternalWbAccountBinding(account_id=A, supplier_id="sid-pilot"))
    db.flush()
    record = dict(srid="no-support-chat", nmId=900, reportId=77, rrdId=700, quantity=1, docTypeName="Возврат",
                  sellerOperName="Возврат", orderDt="2026-11-01", saleDt=DAY.isoformat(),
                  retailAmount="2750.25", currency="RUB")
    stats = save_sales_page(db, A, "sid-pilot", [record], datetime.now(timezone.utc))
    assert stats["added"] == 1
    db.commit()
    result = query(db, group="wb_sales", article="900", **PERIOD)
    assert result["total"] == 1 and result["items"][0]["href"] is None
    assert result["totals"]["wb_sales_amounts"] == [{"currency": "RUB", "amount": "2750.25"}]
    assert result["totals"]["amount_kopecks"] == 0
    assert query(db, account_id=B, group="wb_sales", **PERIOD)["total"] == 0
    assert query(db, group="wb_sales", article="100", **PERIOD)["total"] == 0
    assert query(db, group="wb_sales", period="custom", date_from=DAY+timedelta(days=1),
                 date_to=DAY+timedelta(days=1))["total"] == 0


def test_legacy_and_report_rows_do_not_double_financial_totals(db):
    db.add_all([
        SalesReportOperation(account_id=A, report_id=report, rrd_id="500", rid="purchase",
                             nm_id="100", operation="return", event_date=DAY, amount=amount, currency="RUB")
        for report, amount in [("", "100.00"), ("71", "110.00"), ("72", "120.00")]
    ])
    db.add(SalesReportOperation(account_id=B, report_id="", rrd_id="500", rid="purchase",
                               nm_id="100", operation="return", event_date=DAY, amount="80.00", currency="RUB"))
    db.commit()
    result = query(db, group="wb_sales", **PERIOD)
    assert result["totals"]["wb_sales_count"] == 2
    assert result["totals"]["wb_sales_amounts"] == [{"currency": "RUB", "amount": "230.00"}]
    assert {row["report_id"] for row in result["items"]} == {"71", "72"}
    other = query(db, account_id=B, group="wb_sales", **PERIOD)
    assert other["totals"]["wb_sales_amounts"] == [{"currency": "RUB", "amount": "80.00"}]


def test_finance_reconciles_gross_totals_channels_products_and_drilldowns(db):
    claim(db, SHARED)
    claim(db, SHARED, account=B)
    operation(db, 1, 1, "in_lk", 12000, SHARED)
    operation(db, 2, 4, "in_lk", 12000, SHARED)
    operation(db, 3, 1, "outside_lk", 6000)
    operation(db, 4, 1, "partial_compensation", 350)
    operation(db, 5, 1, "in_lk", 12000, SHARED, voided=True)
    operation(db, 6, 3, "write_off", 500)
    operation(db, 7, 2, "in_lk", 12000, SHARED)
    db.commit()
    data = query(db, **PERIOD)
    sums = data["totals"]
    assert (sums["count"], sums["amount_kopecks"]) == (5, 30850)
    assert (sums["return_count"], sums["return_amount_kopecks"], sums["return_average_kopecks"]) == (3, 30000, 10000)
    assert (sums["expense_count"], sums["expense_amount_kopecks"]) == (2, 850)
    assert sums["net_loss_kopecks"] is None
    assert sums["duplicate_count"] == 2 and sums["unmatched_count"] == 0
    assert ids(data) == {1, 2, 3, 4, 6}
    channels = {c["code"]: (c["count"], c["amount_kopecks"]) for c in data["channels"] if c["count"]}
    assert channels == {"in_lk": (2, 24000), "outside_lk": (1, 6000),
                        "partial_compensation": (1, 350), "write_off": (1, 500)}
    assert all(c["label"] for c in data["channels"])
    for group, expected in (("returns", {1, 2, 3}), ("expenses", {4, 6}), ("duplicates", {1, 2})):
        section = query(db, group=group, **PERIOD)
        assert ids(section) == expected and section["total"] == len(expected)
        assert section["totals"] == sums and section["channels"] == data["channels"]
    outside = query(db, operation_type="outside_lk", **PERIOD)
    assert ids(outside) == {3} and outside["totals"] == sums and outside["channels"] == data["channels"]
    product = query(db, article="100", **PERIOD)
    assert product["totals"]["amount_kopecks"] == 30350 and ids(product) == {1, 2, 3, 4}
    combined = query(db, account_id="all", **PERIOD)
    assert combined["totals"]["amount_kopecks"] == 42850
    assert {(p["account_id"], p["article"]): (p["count"], p["amount_kopecks"], p["return_count"],
            p["return_amount_kopecks"]) for p in combined["products"]} == {
        (A, "100"): (4, 30350, 3, 30000), (A, "200"): (1, 500, 0, 0), (B, "100"): (1, 12000, 1, 12000)}
    dupes = query(db, account_id="all", group="duplicates", **PERIOD)
    assert ids(dupes) == {1, 2}
    for item in dupes["items"]:
        assert item["issues"] and set(item["related_ids"]) == {1, 2} - {item["operation_id"]}
        assert item["account_id"] == A and item["request_number"] == SHARED
        assert str(item["day"]) == DAY.isoformat() and item["type_label"]
        link = parse_qs(urlsplit(item["claim_href"]).query)
        assert link["account_id"] == [A] and link["request_number"] == [SHARED]
        detail = parse_qs(urlsplit(item["href"]).query)
        assert detail["account_id"] == [A] and detail["report_id"] == [str(item["report_id"])]
        assert detail["operation_id"] == [str(item["operation_id"])]


def test_unmatched_uses_exact_claim_identity_and_checks_known_sku(db):
    claim(db, "other-account", account=B)
    claim(db, "mismatch", sku="200")
    claim(db, "claim-123")
    claim(db, "exact")
    for oid, number in enumerate(("other-account", "mismatch", "claim-12", None, "exact"), 1):
        operation(db, oid, 1, "in_lk", 15000, number)
    operation(db, 6, 1, "in_lk", 9000, "exact")
    operation(db, 7, 1, "outside_lk", 15000)
    db.commit()
    result = query(db, group="unmatched")
    assert result["totals"]["unmatched_count"] == result["total"] == 4
    assert ids(result) == {1, 2, 3, 4} and all(r["issues"] for r in result["items"])
    assert result["totals"]["duplicate_count"] == 0
    assert query(db, group="duplicates")["total"] == 0


def test_claim_cohort_uses_creation_date_and_checks_in_lk_payments_across_all_dates(db):
    for key in ("earlier", "later", "no-date", "void", "outside", "compensation"):
        claim(db, key)
    claim(db, "moscow-day", stamp="2026-12-04T21:00:00Z")
    claim(db, "next-day", stamp="2026-12-05T21:00:00Z")
    claim(db, "void", account=B)
    operation(db, 1, 1, "in_lk", 10, "earlier", day=DAY - timedelta(days=1))
    operation(db, 2, 1, "in_lk", 30, "later", day=DAY + timedelta(days=1))
    operation(db, 3, 1, "in_lk", 50, "no-date", day=None)
    operation(db, 4, 1, "in_lk", 70, "void", voided=True)
    operation(db, 5, 1, "outside_lk", 90, "outside")
    operation(db, 6, 1, "partial_compensation", 110, "compensation")
    operation(db, 7, 2, "in_lk", 70, "void")
    db.commit()
    missing = query(db, group="claims_without_payment", **PERIOD)
    assert missing["total"] == missing["totals"]["claims_without_payment"] == 4
    assert {row["request_number"] for row in missing["items"]} == {"void", "outside", "compensation", "moscow-day"}
    assert all(row["claim_href"] and row["account_id"] == A for row in missing["items"])
    assert missing["totals"]["amount_kopecks"] == 200
    dated = query(db, **PERIOD)
    assert ids(dated) == {5, 6} and dated["totals"]["undated_count"] == 1
    undated = query(db, group="undated", **PERIOD)
    assert ids(undated) == {3} and undated["items"][0]["day"] is None
    assert undated["totals"] == dated["totals"]
    assert query(db, period="all")["totals"]["amount_kopecks"] == 290


def test_history_is_evidence_not_a_second_payment_and_uses_exact_account_and_order(db):
    from app.models import OrderSnapshot, ReturnHistorySnapshot
    for acct, cid in ((A, 1), (B, 2)):
        db.add(OrderSnapshot(account_id=acct, chat_id=cid, rid="same-rid", nm_id="100"))
        db.add(ReturnHistorySnapshot(account_id=acct, sale_id="R1", rid="same-rid", nm_id="100",
                                     event_date=datetime(2026,12,4,21), amount=555.25, currency="RUB"))
        db.add(ReturnSnapshot(account_id=acct, request_number="same-claim", rid="same-rid",
                              raw_json='{"id":"same-claim","nm_id":100,"srid":"same-rid"}'))
    db.add(ReturnHistorySnapshot(account_id=A, sale_id="R2", rid="same-rid", nm_id="200",
                                 event_date=datetime(2026,12,5,20,59), amount=1234.56))
    db.add(ReturnHistorySnapshot(account_id=A, sale_id="R3", rid="other", nm_id="100",
                                 event_date=datetime(2026,12,5,21), amount=1234.56))
    operation(db, 9, 1, "in_lk", 900, "same-claim")
    db.commit()
    result = query(db, "all", group="wb_history", **PERIOD)
    assert result["totals"]["wb_history_count"] == result["total"] == 3
    assert result["totals"]["amount_kopecks"] == 900
    assert sum(p["wb_history_count"] for p in result["products"]) == 3
    assert all("amount_kopecks" not in row for row in result["items"])
    for item in result["items"]:
        if item["sale_id"] == "R2":
            assert not item["claim_href"] and not item["href"] and not item["related_ids"]
        else:
            assert item["chat_id"] == (1 if item["account_id"] == A else 2)
            assert item["related_ids"] == ([9] if item["account_id"] == A else [])
            assert parse_qs(urlsplit(item["claim_href"]).query)["account_id"] == [item["account_id"]]
    assert query(db, **PERIOD)["items"][0]["history_count"] == 1
    assert query(db, article="200", group="wb_history", **PERIOD)["total"] == 1


def test_equal_date_pagination_is_stable_and_empty_period_has_no_average(db):
    for oid in range(1, 24):
        operation(db, oid, 1, "other_expense", oid)
    db.commit()
    first = query(db, page=1, **PERIOD)
    second = query(db, page=2, **PERIOD)
    assert first["total"] == second["total"] == 23
    assert len(first["items"]) == 20 and len(second["items"]) == 3
    assert not ids(first) & ids(second) and ids(first) | ids(second) == set(range(1, 24))
    assert first["totals"] == second["totals"] and first["totals"]["amount_kopecks"] == sum(range(1, 24))
    assert first["totals"]["return_average_kopecks"] is None
    empty = query(db, period="custom", date_from=DAY + timedelta(days=1), date_to=DAY + timedelta(days=1))
    assert empty["total"] == empty["totals"]["amount_kopecks"] == 0
    assert empty["totals"]["return_average_kopecks"] is None
