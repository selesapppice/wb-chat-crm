"""Order events and buyer claims are different records, even for the same RID."""
import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.case_services import cache_order_from_chat, case_card_payload
from app.database import Base
from app.models import Account, Chat, ReturnHistorySnapshot, ReturnSnapshot


@pytest.fixture
def drawer():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine, expire_on_commit=False) as db:
            db.add_all(Account(id=key, name=key, token_env="UNUSED") for key in ("pilot", "other"))
            db.flush()
            chat = Chat(account_id="pilot", wb_chat_id="buyer", article="123",
                        raw_json=json.dumps({"goodCard": {"rid": "order", "nmID": 123}}))
            db.add(chat)
            db.flush()
            cache_order_from_chat(db, chat)
            db.commit()
            yield db, chat
    finally:
        engine.dispose()


def event(sale, *, day=2, account="pilot", rid="order", article="123", **raw):
    return ReturnHistorySnapshot(
        account_id=account, sale_id=sale, rid=rid, nm_id=article, amount=9999, currency="RUB",
        event_date=datetime(2026, 11, day, tzinfo=timezone.utc), raw_json=json.dumps(raw),
    )


def claim(number, **fields):
    return ReturnSnapshot(account_id="pilot", request_number=number, rid="order", source="official",
                          raw_json=json.dumps({"id": number, "srid": "order", "nm_id": 123, **fields}))


def test_history_is_not_a_claim_and_never_uses_seller_proceeds_or_revision_dates(drawer):
    db, chat = drawer
    db.add_all([
        event("R-old", day=1, forPay=80, lastChangeDate="2026-11-01T11:00:00Z"),
        event("R-new", day=3, finishedPrice=-200.75, date="2026-11-03T21:30:00Z", currencyCode=398),
        event("R-mid", saleDate="2026-11-02T23:00:00", finishedPrice=-9),
    ])
    db.commit()
    ctx = case_card_payload(db, chat)["case_context"]
    assert ctx["return_claim_created_at"] is None and ctx["return_request_number"] is None
    assert ctx["return_operations"] == [
        {"id": "R-new", "date": "2026-11-03T21:30:00+00:00", "amount": 200.75, "currency": "KZT"},
        {"id": "R-mid", "date": "2026-11-02", "amount": 9, "currency": None},
        {"id": "R-old", "date": None, "amount": None, "currency": None},
    ]
    assert (ctx["return_operation_id"], ctx["return_amount"], ctx["return_currency"]) == ("R-new", 200.75, "KZT")


def test_switching_claim_keeps_order_events_separate_from_claim_dates_and_prices(drawer):
    db, chat = drawer
    db.add_all([
        event("R-one", day=1, date="2026-11-01", finishedPrice=-350, currencyCode="643"),
        event("R-two", day=2, date="2026-11-02", finishedPrice=-250, currencyCode="643"),
        claim("A", dt="2026-10-25T16:40:00", currency_code="643", price=800),
        claim("B", dt_update="2026-10-27T12:00:00"),
    ])
    db.commit()
    for number, date, price in [(None, None, None), ("A", "2026-10-25T16:40:00+03:00", 800), ("B", None, None)]:
        ctx = case_card_payload(db, chat, return_number=number)["case_context"]
        assert ctx["return_request_number"] == number
        assert ctx["return_claim_created_at"] == date and ctx["return_claim_price"] == price
        assert ctx["return_operation_id"] is None and ctx["return_amount"] is None
        assert [op["id"] for op in ctx["return_operations"]] == ["R-two", "R-one"]


def test_only_consistent_return_rows_for_the_confirmed_order_are_visible(drawer):
    db, chat = drawer
    db.add_all([
        event("R-only", srid="order", nmId=123, saleID="R-only"),
        event("R-only", account="other", finishedPrice=1000),
        event("S-sale"), event("R-unrelated", rid="other"), event("R-other-article", article="456"),
        event("R-conflict", srid="order", rId="other"), event("R-bad-product", nmId=456),
        event("R-bad-sale", saleID="S-sale"),
    ])
    db.commit()
    ctx = case_card_payload(db, chat)["case_context"]
    assert ctx["return_operations"] == [
        {"id": "R-only", "date": "2026-11-02T00:00:00+00:00", "amount": None, "currency": None},
    ]
    chat.raw_json = json.dumps({"goodCard": {"rid": "order", "srid": "other", "nmID": 123}})
    db.commit()
    ctx = case_card_payload(db, chat)["case_context"]
    assert ctx["return_operations"] == [] and ctx["return_operation_id"] is None
