"""Product cards and price quotes age separately in the order drawer."""

import asyncio
import json
from datetime import timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import case_services as cases
from app.config import Settings
from app.database import Base
from app.models import Account, Chat, ProductSnapshot, SyncState, utcnow


def _product():
    return ProductSnapshot(
        account_id="zhelezoglo", nm_id="123", source="wb",
        refreshed_at=utcnow() - timedelta(days=3),
        card_json=json.dumps({"nm_id": 123, "title": "Лампа", "brand": "A",
                              "dimensions": {"length": 50, "height": 15}}),
        price_json=json.dumps({"price": 100, "discounted_price": 80, "currency": "BYN", "currency_confirmed": True}),
    )


def test_partial_card_and_missing_quote_keep_prior_observation_times():
    row = _product()
    observed = row.refreshed_at.isoformat()
    cases._store_product_parts(row, {"nm_id": 123, "title": "Товар не определён", "brand": "B",
                                    "dimensions": {"length": 60}}, None)
    card = json.loads(row.card_json)
    assert card["title"] == "Лампа" and card["brand"] == "B"
    assert card["dimensions"] == {"length": 60, "height": 15}
    assert set(card["_crm_cache"]["product"]["retained_fields"]) == {"title", "dimensions.height"}
    assert card["_crm_cache"]["price"]["retained_fields"] == ["*"]
    assert all(block["stale"] and block["observed_at"] == observed for block in card["_crm_cache"].values())
    assert json.loads(row.price_json)["discounted_price"] == 80
    cases._store_product_parts(row, None, None)
    assert json.loads(row.card_json)["_crm_cache"]["product"]["observed_at"] == observed


def test_quote_is_atomic_and_recovery_resets_both_markers():
    row = _product()
    cases._store_product_parts(row, None, {"price": 120, "currency": "BYN"})
    assert json.loads(row.price_json)["price"] == 100
    cases._store_product_parts(row, {"nm_id": 123, "title": "Товар", "brand": "A",
                                    "dimensions": {"length": 50, "height": 15}},
                               {"price": 120, "discounted_price": 90, "currency": "BYN", "currency_confirmed": True})
    assert json.loads(row.price_json)["price"] == 120
    assert json.loads(row.price_json)["nm_id"] == "123"
    assert not any(part["stale"] for part in json.loads(row.card_json)["_crm_cache"].values())


def test_catalog_does_not_make_an_old_price_new():
    row = _product()
    observed, raw = row.refreshed_at.isoformat(), row.price_json
    cases._store_product_parts(row, {"nm_id": 123, "title": "Новое название"})
    card = json.loads(row.card_json)
    assert row.price_json == raw and card["_crm_cache"]["price"]["observed_at"] == observed
    assert card["brand"] == "A" and card["_crm_cache"]["product"]["stale"]


def test_never_merge_different_article():
    row = _product()
    cases._store_product_parts(row, {"nm_id": 999, "title": "Другой"}, {"nmID": 999, "price": 1000})
    assert json.loads(row.card_json)["title"] == "Лампа"
    assert json.loads(row.price_json)["price"] == 100
    row.card_json = '{"nm_id": 999, "title": "wrong"}'
    cases._store_product_parts(row, None, None)
    assert "title" not in json.loads(row.card_json)
    assert json.loads(row.price_json) is None


def test_failed_calls_keep_cached_values_and_do_not_persist_token(monkeypatch):
    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get_price(self, nm_id):
            raise RuntimeError("WB API 429 secret-for-test")

        async def get_card(self, nm_id):
            return None

    monkeypatch.setattr(cases, "WBProductClient", Client)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        row = _product()
        db.add_all([Account(id=row.account_id, name="Пилот", token_env="Z"), row,
                    Chat(wb_chat_id="example", account_id=row.account_id, article="123", product="Из беседы")])
        db.commit()
        asyncio.run(cases.sync_product_cache(db, Settings(_env_file=None), row.account_id, "secret-for-test"))
        assert json.loads(row.card_json)["title"] == "Лампа"
        assert json.loads(row.price_json)["price"] == 100
        status = db.query(SyncState).filter_by(source="products").one()
        assert status.status == "partial" and "429" in status.last_error
        assert "secret-for-test" not in row.last_error + status.last_error
    engine.dispose()
