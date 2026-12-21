import json
from datetime import datetime, timezone, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.case_services import case_card_payload
from app.database import Base
from app.models import Account, Chat, InternalWbAccountBinding, OrderSnapshot, SalesReportOperation
from app.sales_report import save_sales_page

STAMP = datetime(2026, 6, 8, tzinfo=timezone.utc)
SALE = dict(srid="purchase", nmId=123, reportId=77, rrdId=1, quantity=1, docTypeName="Продажа", sellerOperName="Продажа",
            orderDt="2026-06-02T22:30:00Z", saleDt="2026-06-04T09:30:00Z", retailAmount="1500",
            officeName="Склад", title="Товар из отчёта", vendorCode="ABCDE", currency="RUB")


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        for i, name in enumerate(("test", "other"), 1):
            db.add(Account(id=name, name=name, token_env="test"))
            db.add(InternalWbAccountBinding(account_id=name, supplier_id="sid-"+name))
            db.add(Chat(id=i, wb_chat_id="chat-"+name, account_id=name, article="123",
                        raw_json=json.dumps({"goodCard": {"rid": "purchase", "nmID": 123,
                                                         "date": "0001-01-01T00:00:00Z", "price": 0}})))
            db.add(OrderSnapshot(account_id=name, rid="purchase", nm_id="123", chat_id=i))
        db.commit()
        yield db
    engine.dispose()


def put(db, *rows):
    return save_sales_page(db, "test", "sid-test", rows, STAMP)["added"]


def test_order_evidence_is_separate_and_scoped(db):
    ret = dict(SALE, rrdId=2, docTypeName="Возврат", sellerOperName="Возврат", saleDt="2026-06-06")
    assert put(db, SALE, SALE, ret) == 2
    assert put(db, SALE, ret) == 0
    payload = case_card_payload(db, db.get(Chat, 1))
    ctx = payload["chat_context"]
    assert ctx["order_date"] == "2026-06-03" and ctx["date_sources"]["order_date"] == "sales_report"
    assert ctx["order_price"] is None and ctx["currency"] is None and ctx["delivery_status"] is None
    assert ctx["warehouse"] == "Склад" and ctx["warehouse_source"] == "sales_report"
    assert payload["card"]["title"] == SALE["title"]
    assert payload["card"]["vendor_code"] == "ABCDE"
    assert payload["diagnostics"]["network_requests"] == 0
    assert not payload["return"]["linked_numbers"]
    assert [v["operation"] for v in payload["sales_report"]["rows"]] == ["sale", "return"]
    assert payload["sales_report"]["rows"][0]["amount"] == "1500.00"
    assert case_card_payload(db, db.get(Chat, 2))["sales_report"] is None
    with pytest.raises(ValueError):
        save_sales_page(db, "test", "sid-other", [SALE], STAMP)
    chat = db.get(Chat, 1)
    chat.article = "456"
    assert case_card_payload(db, chat)["sales_report"] is None


@pytest.mark.parametrize("change", [dict(nmId=None), dict(reportId=None), dict(srid=""), dict(sellerOperName="Логистика"),
                                     dict(quantity=True), dict(quantity=2), dict(rrdId=None), dict(srid=None)])
def test_no_guesses(db, change):
    assert put(db, dict(SALE, **change)) == 0


def test_purchase_without_chat_is_retained_and_links_only_after_exact_match(db):
    unrelated = dict(SALE, srid="purchase-without-chat", nmId=999)
    assert put(db, unrelated) == 1
    assert case_card_payload(db, db.get(Chat, 1))["sales_report"] is None
    chat = db.get(Chat, 1)
    order = db.query(OrderSnapshot).filter_by(chat_id=1).one()
    # Even the same purchase ID must not attach another article's amounts.
    chat.raw_json = json.dumps({"goodCard": {"rid": unrelated["srid"], "nmID": 123}})
    order.rid = unrelated["srid"]
    assert case_card_payload(db, chat)["sales_report"] is None
    chat.article = order.nm_id = "999"
    chat.raw_json = json.dumps({"goodCard": {"rid": unrelated["srid"], "nmID": 999}})
    assert case_card_payload(db, chat)["sales_report"]["rows"][0]["amount"] == "1500.00"
    assert put(db, unrelated) == 0
    assert db.query(SalesReportOperation).count() == 1
    assert case_card_payload(db, db.get(Chat, 2))["sales_report"] is None


def test_ambiguity_and_preserving_chat_fields(db):
    assert put(db, SALE, dict(SALE, retailAmount="1800")) == 0
    chat = db.get(Chat, 1)
    chat.raw_json = json.dumps({"goodCard": {"rid": "purchase", "nmID": 123, "date": "2026-06-01",
                                             "price": 1234, "priceCurrency": "RUB"}})
    assert put(db, dict(SALE, retailAmount="NaN", currency="", saleDt="0001-01-01"),
               dict(SALE, rrdId=2, officeName="Другой", orderDt="2026-06-04")) == 2
    payload = case_card_payload(db, chat)
    ctx = payload["chat_context"]
    assert ctx["order_date"] == "2026-06-01" and ctx["order_price"] == 1234
    assert not ctx["warehouse"] and not ctx["date_sources"]
    row = db.get(SalesReportOperation, ("test", "77", "1"))
    assert row.currency is None and row.amount is None and row.event_date is None


def test_replay_enriches_missing_facts_without_duplicate_or_invented_price(db):
    assert put(db, dict(SALE, orderDt=None, officeName=None, currency=None)) == 1
    before = case_card_payload(db, db.get(Chat, 1))
    assert before["chat_context"]["order_date"] is None
    result = save_sales_page(db, "test", "sid-test", [SALE], STAMP + timedelta(days=1))
    assert result == {"added": 0, "updated": 1, "matched": 1, "conflicts": 0}
    assert db.query(SalesReportOperation).count() == 1
    after = case_card_payload(db, db.get(Chat, 1))
    assert after["chat_context"]["order_date"] == "2026-06-03"
    assert after["chat_context"]["warehouse"] == "Склад"
    assert after["chat_context"]["order_price"] is None
    assert after["sales_report"]["rows"][0]["currency"] == "RUB"
    assert save_sales_page(db, "test", "sid-test", [SALE], STAMP + timedelta(days=2))["updated"] == 0
    assert case_card_payload(db, db.get(Chat, 2))["sales_report"] is None


@pytest.mark.parametrize("change", [dict(retailAmount="1700"), dict(currency="BYN"),
                                   dict(orderDt="2026-06-05"),
                                   dict(docTypeName="Возврат", sellerOperName="Возврат")])
def test_replay_conflict_does_not_mix_facts(db, change):
    assert put(db, dict(SALE, officeName=None)) == 1
    result = save_sales_page(db, "test", "sid-test", [dict(SALE, **change)], STAMP + timedelta(days=1))
    assert result == {"added": 0, "updated": 0, "matched": 0, "conflicts": 1}
    row = db.get(SalesReportOperation, ("test", "77", "1"))
    assert row.warehouse is None and row.amount == "1500.00" and row.currency == "RUB"
    assert row.operation == "sale"


def test_older_observation_does_not_fill_newer_record(db):
    assert put(db, dict(SALE, officeName=None)) == 1
    result = save_sales_page(db, "test", "sid-test", [SALE], STAMP - timedelta(days=1))
    assert result["updated"] == 0
    assert db.get(SalesReportOperation, ("test", "77", "1")).warehouse is None


def test_report_identity_preserves_distinct_rows_and_supersedes_legacy(db):
    db.add(SalesReportOperation(account_id="test", report_id="", rrd_id="1", rid="purchase",
                               nm_id="123", operation="sale", amount="1400.00", currency="RUB"))
    db.flush()
    assert put(db, SALE, dict(SALE, reportId=78, retailAmount="1200")) == 2
    assert put(db, SALE, dict(SALE, reportId=78, retailAmount="1200")) == 0
    assert db.query(SalesReportOperation).count() == 3
    assert db.get(SalesReportOperation, ("test", "", "1")).amount == "1400.00"
    rows = case_card_payload(db, db.get(Chat, 1))["sales_report"]["rows"]
    assert {row["report_id"] for row in rows} == {"77", "78"}
    assert {row["amount"] for row in rows} == {"1500.00", "1200.00"}


def test_calculated_price_from_report_fields(db):
    from app.sales_report import calculated_price
    ret = dict(SALE, rrdId=2, docTypeName="Возврат", sellerOperName="Возврат")
    priced = dict(SALE, retailPriceWithDisc="1000", spp="17.5")
    assert put(db, priced, ret) == 2
    rows = case_card_payload(db, db.get(Chat, 1))["sales_report"]["rows"]
    assert rows[0]["calculated_price"] == "825.00" and rows[0]["amount"] == "1500.00"
    assert rows[1]["calculated_price"] is None
    # Повтор без новых полей не затирает; старая запись без цены дополняется.
    assert put(db, SALE) == 0
    assert calculated_price("1000", None) is None
    assert calculated_price("1000", "100") is None
    assert calculated_price("0", "10") is None
    assert calculated_price("999.99", "0") == "999.99"
