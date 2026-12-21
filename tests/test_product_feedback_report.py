from datetime import date, datetime, timedelta, timezone
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, Chat, InternalWbAccountBinding, SellerProductFeedbackReport as Report
from app.product_feedback_report import product_feedback_for, save_product_feedback


START, END = date(2025, 12, 8), date(2026, 12, 6)
STAMP = datetime(2026, 12, 7, 9, tzinfo=timezone(timedelta(hours=3)))
NM = "784149102"
PHOTO = "https://basket-12.wbbasket.ru/vol7841/part784149/784149102/images/big/1.webp"
ITEM = dict(nmId=int(NM), name="Лампа", vendorCode="L1", brandName="Свет", subjectName="Лампы",
            mainPhoto=PHOTO, feedbackCount={"current": 429}, isShadowed=False, rating=8.5,
            feedbackRating={"current": 0, "percentile": None}, disqualified=63, blocked=33, frozen=0,
            oneStar={"current": 9}, twoStar={"current": 2}, threeStar={"current": 2},
            fourStar={"current": 32}, fiveStar={"current": 384}, pinnedFeedback={"text": "PRIVATE"})


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for name in ("test", "other"):
            session.add(Account(id=name, name=name, token_env="test"))
            session.add(InternalWbAccountBinding(account_id=name, supplier_id="sid-" + name))
        session.add_all([Chat(account_id="test", wb_chat_id="first", article=NM),
                         Chat(account_id="test", wb_chat_id="second", article=NM),
                         Chat(account_id="test", wb_chat_id="demo", article="12", is_demo=True),
                         Chat(account_id="other", wb_chat_id="other", article="34")])
        session.commit()
        yield session
    engine.dispose()


def groups(*items):
    return {"distributionGroups": [{"items": [row]} for row in items]}


def save(db, payload, **overrides):
    params = dict(account_id="test", supplier_id="sid-test", nm_ids=[int(NM)],
                  period_from=START, period_to=END, observed_at=STAMP)
    return save_product_feedback(db, payload=payload, **{**params, **overrides})


@pytest.mark.parametrize("wrapper", [lambda g: g, lambda g: {"data": g}, lambda g: {"result": {"data": g}}])
def test_projection_and_transaction(db, wrapper):
    payload = wrapper(groups(ITEM, ITEM))
    assert save(db, payload) == 1
    assert save(db, payload) == 0
    assert product_feedback_for(db, "test", int(NM)) == dict(
        nm_id=NM, period_from="2025-12-08", period_to="2026-12-06", observed_at="2026-12-07T06:00:00+00:00",
        feedback_count=429, feedback_rating=0, stars=[9, 2, 2, 32, 384], disqualified=63, blocked=33,
        frozen=0, is_shadowed=False, title="Лампа", brand="Свет", subject="Лампы", vendor_code="L1",
        main_photo=PHOTO)
    stored = db.get(Report, ("test", NM)).facts_json
    assert "PRIVATE" not in stored and "rating" not in json.loads(stored)
    assert product_feedback_for(db, "other", NM) is None
    db.rollback()
    assert product_feedback_for(db, "test", NM) is None


def test_scope_and_guards(db):
    payload = groups(ITEM, dict(ITEM, nmId=12), dict(ITEM, nmId=34), dict(ITEM, nmId=56))
    assert save(db, payload, nm_ids=["12", "34", "56"]) == 0
    assert save(db, payload, nm_ids=[NM, "12", "34", "56"]) == 1
    with pytest.raises(ValueError):
        save(db, payload, supplier_id="sid-other")
    with pytest.raises(ValueError):
        save(db, payload, period_from=END, period_to=START)
    with pytest.raises(ValueError):
        save(db, payload, observed_at=STAMP.replace(tzinfo=None))
    db.get(Account, "test").enabled = False
    with pytest.raises(ValueError):
        save(db, payload)


def test_no_fallback_rating_or_untrusted_media(db):
    item = dict(ITEM, feedbackRating={"percentile": 4.9}, mainPhoto=PHOTO + "?key=PRIVATE",
                name="<script>PRIVATE</script>", brandName={"name": "PRIVATE"})
    assert save(db, groups(item)) == 1
    result = product_feedback_for(db, "test", NM)
    assert result["feedback_rating"] is result["main_photo"] is result["title"] is result["brand"] is None
    assert "PRIVATE" not in db.get(Report, ("test", NM)).facts_json


@pytest.mark.parametrize("updates", [
    {"feedbackCount": {"current": 430}}, {"twoStar": {"current": True}}, {"blocked": -1},
    {"frozen": False}, {"isShadowed": 0}, {"oneStar": {}}, {"feedbackRating": {"current": float("nan")}},
])
def test_malformed_counts_and_conflicting_duplicates(db, updates):
    assert save(db, groups(dict(ITEM, **updates))) == 0
    assert save(db, groups(ITEM, dict(ITEM, blocked=32))) == 0
    assert save(db, dict(groups(ITEM), data=groups(ITEM))) == 0
    assert product_feedback_for(db, "test", NM) is None


def test_preserve_last_good_snapshot_and_accept_newer(db):
    assert save(db, groups(ITEM)) == 1
    db.commit()
    later = STAMP + timedelta(hours=1)
    changed = groups(dict(ITEM, blocked=31, feedbackRating={"current": 4.6}))
    assert save(db, changed, observed_at=STAMP - timedelta(hours=1)) == 0
    for payload in ({}, groups(), groups({"nmId": NM}), groups(dict(ITEM, feedbackRating=None))):
        assert save(db, payload, observed_at=later) == 0
    assert product_feedback_for(db, "test", NM)["blocked"] == 33
    assert save(db, changed, observed_at=later) == 1
    result = product_feedback_for(db, "test", NM)
    assert result["blocked"] == 31 and result["feedback_rating"] == 4.6
