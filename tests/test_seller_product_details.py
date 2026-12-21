from datetime import datetime, timedelta, timezone
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, Chat, InternalWbAccountBinding, SellerProductDetail
from app.seller_product_details import save_product_details, seller_product_for


STAMP = datetime(2026, 12, 7, 9, tzinfo=timezone(timedelta(hours=3)))
UTC = "2026-12-07T06:00:00+00:00"
COMMON = dict(nmID=123, vendorCode="L1", title="Лампа", brand="Свет", subject="Лампы", colors=["белый"])
CATALOG = dict(
    **COMMON, imtID=456, updateAt="2026-12-01T00:00:00Z", stocks=0, discount=8,
    sizes=[dict(sizeID=1, techSize="M", skus=["000123"], wbSize="42", currency="RUB", currentPrice=2400)],
    meta=dict(dimensionsWarning=False, hasDimensionDeviation=True, tnvedWarning=False, needKiz=False,
              needUIN=False, noWeightBruttoWarning=False, hasWeightBruttoDeviation=False,
              richModerationFail=False, hasCutoutPhoto=True, withABTest=False,
              ratingData=dict(rating=8, isCardRated=True)),
    externalBan=dict(isBan=False, isProcessing=False, reasonRu=""),
    certificate=dict(status="active", isProcessing=False), feedbackRating=0, feedbacks=dict(rating=4.8, count=120),
    hasPaidOptions=dict(hasPhotoTags=True, hasRichContent=False, hasAutoplayVideo=False, hasClientTryOn=False),
)
PRICES = dict(
    **COMMON, subjectParent="Освещение", isoCode4217="RUB", prices=[2400, 2400.5],
    discountedPrices=[2208, 2208.46], clubDiscountedPrices=[2100, 2100.5], discount=8,
    addClubDiscount=0, competitivePrice=2000.5, editableSizePrice=True, isCompetitivePrice=False,
    isClientPersonalDiscountDisabled=False, quarantine=dict(applied=False),
)


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for name in ("test", "other"):
            session.add(Account(id=name, name=name, token_env="test"))
            session.add(InternalWbAccountBinding(account_id=name, supplier_id="sid-" + name))
        session.add_all([Chat(account_id="test", wb_chat_id="first", article="123"),
                         Chat(account_id="test", wb_chat_id="second", article="123"),
                         Chat(account_id="test", wb_chat_id="demo", article="12", is_demo=True),
                         Chat(account_id="other", wb_chat_id="other", article="34")])
        session.commit()
        yield session
    engine.dispose()


def put(db, *rows, **kwargs):
    params = dict(account_id="test", supplier_id="sid-test", kind="catalog", nm_ids=["123"], observed_at=STAMP)
    return save_product_details(db, rows=rows, **{**params, **kwargs})


def test_two_independent_snapshots_preserve_wb_fields(db):
    assert seller_product_for(db, "test", 123) is None
    assert put(db, CATALOG, CATALOG) == 1
    assert put(db, CATALOG) == 0
    assert seller_product_for(db, "test", 123) == dict(nm_id="123", catalog=dict(CATALOG, observed_at=UTC),
                                                        prices=None)
    assert put(db, PRICES, kind="prices") == 1
    assert seller_product_for(db, "test", "123") == dict(nm_id="123", catalog=dict(CATALOG, observed_at=UTC),
                                                         prices=dict(PRICES, observed_at=UTC))
    assert seller_product_for(db, "other", 123) is None
    db.rollback()
    assert seller_product_for(db, "test", 123) is None


def test_known_article_in_matching_enabled_account_only(db):
    rows = [dict(CATALOG, nmID=nm) for nm in (12, 34, 56, 123)]
    assert put(db, *rows, nm_ids=[12, 34, 56]) == 0
    assert put(db, *rows, nm_ids=[12, 34, 56, 123]) == 1
    with pytest.raises(ValueError):
        put(db, CATALOG, supplier_id="sid-other")
    with pytest.raises(ValueError):
        put(db, CATALOG, kind="extra")
    with pytest.raises(ValueError):
        put(db, CATALOG, observed_at=STAMP.replace(tzinfo=None))
    db.get(Account, "test").enabled = False
    with pytest.raises(ValueError):
        put(db, CATALOG)


def test_conflicts_and_older_response_do_not_replace_data(db):
    assert put(db, CATALOG, dict(CATALOG, title="Другой")) == 0
    assert put(db, dict(CATALOG, nmId=234)) == 0
    assert put(db, dict(CATALOG, nmID="123")) == 0
    assert put(db, CATALOG) == 1
    db.commit()
    changed = dict(CATALOG, stocks=5)
    assert put(db, changed, observed_at=STAMP - timedelta(hours=1)) == 0
    assert put(db, {"nmID": 123}, observed_at=STAMP + timedelta(hours=1)) == 0
    assert seller_product_for(db, "test", 123)["catalog"]["stocks"] == 0
    assert put(db, changed, observed_at=STAMP + timedelta(hours=1)) == 1
    assert seller_product_for(db, "test", 123)["catalog"]["stocks"] == 5


def test_recursive_allowlist_and_read_projection(db):
    row = dict(CATALOG, supplierID="PRIVATE", photos=["PRIVATE"], title="https://example.org/PRIVATE",
               vendorCode="token=PRIVATE", stocks=True, feedbackRating=float("nan"),
               meta={"unknown": "PRIVATE", "ratingData": {"rating": 7, "isCardRated": 1, "sid": "PRIVATE"}},
               sizes=[dict(CATALOG["sizes"][0], url="PRIVATE", currentPrice=False)], prices=[111])
    assert put(db, row) == 1
    stored = db.get(SellerProductDetail, ("test", "123", "catalog"))
    assert "PRIVATE" not in stored.facts_json
    facts = json.loads(stored.facts_json)
    assert not {"stocks", "feedbackRating", "prices", "title", "vendorCode"}.intersection(facts)
    assert facts["meta"] == {"ratingData": {"rating": 7}}
    assert "currentPrice" not in facts["sizes"][0]
    stored.facts_json = json.dumps(dict(facts, raw="PRIVATE", observed_at="PRIVATE"))
    assert seller_product_for(db, "test", 123)["catalog"] == dict(facts, observed_at=UTC)
    stored.facts_json = json.dumps(dict(facts, nmID=999))
    assert seller_product_for(db, "test", 123) is None


def test_prices_do_not_shift_invalid_sizes_or_copy_catalog_fields(db):
    row = dict(PRICES, prices=[1, False, 3], competitivePrice=float("inf"), quarantine={"applied": 1},
               stocks=100, sizes=CATALOG["sizes"], editableSizePrice="true", isCompetitivePrice=0)
    assert put(db, row, kind="prices") == 1
    data = seller_product_for(db, "test", 123)
    assert data["catalog"] is None
    prices = data["prices"]
    assert prices["discountedPrices"] == PRICES["discountedPrices"]
    assert not {"prices", "competitivePrice", "quarantine", "stocks", "sizes", "editableSizePrice",
                "isCompetitivePrice"}.intersection(prices)
