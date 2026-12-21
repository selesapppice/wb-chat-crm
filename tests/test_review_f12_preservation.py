"""Official API refreshes must not erase a verified Seller Fetch observation."""

import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app import case_services
from app.config import Settings
from app.database import Base
from app.internal_adapters import REVIEWS_PATH, _apply_reviews
from app.models import Account, InternalWbObservation, ReviewSnapshot, utcnow
from app.review_f12 import backfill_review_f12_from_observations, f12_projection, merge_internal_review_raw
from app.workspace_modules import workspace_analytics, workspace_reviews


def _internal_item(name="Лампа", *, hidden=True):
    return {
        "id": "feedback-1", "valuation": 2,
        "productInfo": {"nmId": 123, "name": name, "supplierArticle": "L-1", "category": "Свет"},
        "feedbackInfo": {"rid": "rid-1", "isHidden": hidden,
                         "excludeFromRating": "notProduct", "feedbackText": "Светит"},
        "supplierComplaints": {"feedbackComplaint": {"status": "review"}},
    }


def _official_item():
    return {
        "id": "feedback-1", "srid": "rid-1", "productValuation": 2,
        "state": "wbRu", "productDetails": {"nmId": 123, "productName": "Лампа WB"},
        "text": "Светит", "createdDate": "2026-12-01T10:00:00Z",
    }


def _engine():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return engine


def test_legacy_official_raw_without_product_details_survives_internal_refresh():
    old_official = {"id": "feedback-1", "productValuation": 4, "state": "wbRu",
                    "text": "Официальный текст", "customOfficialField": "Сохранить"}
    merged = json.loads(merge_internal_review_raw(old_official, _internal_item(), utcnow()))
    assert merged["customOfficialField"] == "Сохранить"
    assert merged["productValuation"] == 4
    assert merged["state"] == "wbRu"
    assert merged["_f12_observation"]["valuation"] == 2


def test_archived_sparse_fetch_does_not_hide_earlier_parent_id():
    engine = _engine()
    try:
        with Session(engine, expire_on_commit=False) as db:
            db.add(Account(id="darashina", name="Дарашина", token_env="D"))
            review = ReviewSnapshot(account_id="darashina", feedback_id="feedback-1")
            db.add(review)
            initial = utcnow() - timedelta(days=1)
            for index, item in enumerate(({**_internal_item(), "parentFeedbackId": "parent"},
                                          {"id": "feedback-1", "feedbackInfo": {"rid": "rid-1"}})):
                db.add(InternalWbObservation(
                    account_id="darashina", supplier_id="sid", source_key="feedback_internal",
                    host="seller-reviews.wildberries.ru", path=REVIEWS_PATH, method="GET",
                    event_id=str(index), event_hash=str(index), request_json="{}", response_size=100,
                    response_json=json.dumps({"data": {"feedbacks": [item]}}), observed_at=initial + timedelta(hours=index),
                ))
            db.commit()
            result = backfill_review_f12_from_observations(db, account_id="darashina", dry_run=False)
            assert result["reviews_restorable"] == 1
            db.commit()
            restored = f12_projection(review.raw_json)
            assert restored["parentFeedbackId"] == "parent" and restored["productInfo"]["name"] == "Лампа"
            assert restored["link_observed_at"]["parentFeedbackId"] == initial.isoformat()
            assert backfill_review_f12_from_observations(db, account_id="darashina")["reviews_restorable"] == 0
    finally:
        engine.dispose()


@pytest.mark.parametrize("internal_first", [True, False])
def test_f12_projection_survives_both_sync_orders_without_stale_status(monkeypatch, internal_first):
    class FakeCaseClient:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def list_feedback_page(self, *, answered, **_):
            return [] if answered else [_official_item()]

    monkeypatch.setattr(case_services, "WBCaseClient", FakeCaseClient)
    engine = _engine()
    try:
        with Session(engine, expire_on_commit=False) as db:
            db.add(Account(id="zhelezoglo", name="Железогло", token_env="Z", enabled=True))
            db.commit()
            old_observation = utcnow() - timedelta(days=1)
            if internal_first:
                _apply_reviews(db, "zhelezoglo", {"data": {"feedbacks": [_internal_item()]}}, old_observation)
                db.commit()
            settings = Settings(_env_file=None, app_mode="live", feedback_cache_minutes=1)
            asyncio.run(case_services.sync_feedback_cache(db, settings, "zhelezoglo", "fake-token"))
            if not internal_first:
                _apply_reviews(db, "zhelezoglo", {"data": {"feedbacks": [_internal_item()]}}, old_observation)
                db.commit()

            review = db.scalar(select(ReviewSnapshot))
            raw = json.loads(review.raw_json)
            f12 = f12_projection(raw)
            assert raw["productDetails"]["nmId"] == 123
            assert raw["_official_source"] == "wb_feedback_api"
            assert f12["source"] == "seller_internal_fetch"
            assert f12["observed_at"] == old_observation.isoformat()
            assert f12["productInfo"]["name"] == "Лампа"
            assert f12["valuation"] == 2 and f12["rid"] == "rid-1"
            assert f12["feedbackInfo"]["excludeFromRating"] == "notProduct"
            assert f12["supplierComplaints"]["feedbackComplaint"]["status"] == "review"
            assert review.rating == 2
            assert review.status_code == "visible" and review.status_source == "official"
            card = workspace_reviews(db=db, account_id="zhelezoglo", rating=None, q="", page=1, page_size=20)["items"][0]
            assert card["product_name"] == "Лампа"
            assert card["complaint_status_raw"] == "review"
            assert card["rating_exclusion_raw"] == "notProduct"
            assert card["f12_observed_at"] == old_observation.isoformat()
            assert workspace_analytics(db=db, account_id="zhelezoglo")["complaint_statuses"] == [
                {"status_raw": "review", "count": 1},
            ]
    finally:
        engine.dispose()


def test_backfill_is_account_scoped_idempotent_and_does_not_change_live_status():
    engine = _engine()
    try:
        with Session(engine, expire_on_commit=False) as db:
            db.add_all([
                Account(id="zhelezoglo", name="Железогло", token_env="Z", enabled=True),
                Account(id="darashina", name="Дарашина", token_env="D", enabled=True),
            ])
            db.flush()
            db.add_all([
                ReviewSnapshot(account_id="zhelezoglo", feedback_id="feedback-1", rating=5,
                               status="Виден", status_code="visible", status_source="official",
                               status_explicit=True, status_observed_at=utcnow(),
                               raw_json=json.dumps(_official_item())),
                ReviewSnapshot(account_id="darashina", feedback_id="feedback-1", rating=5,
                               raw_json=json.dumps(_official_item())),
            ])
            observed = utcnow() - timedelta(days=1)
            db.add_all([
                InternalWbObservation(account_id="zhelezoglo", supplier_id="sid-z", source_key="feedback_internal",
                                      host="seller-reviews.wildberries.ru", path=REVIEWS_PATH, method="GET",
                                      event_id="z", event_hash="z-hash", request_json="{}",
                                      response_json=json.dumps({"data": {"feedbacks": [_internal_item()]}}),
                                      response_size=100, observed_at=observed),
                InternalWbObservation(account_id="darashina", supplier_id="sid-d", source_key="feedback_internal",
                                      host="seller-reviews.wildberries.ru", path=REVIEWS_PATH, method="GET",
                                      event_id="d", event_hash="d-hash", request_json="{}",
                                      response_json=json.dumps({"data": {"feedbacks": [_internal_item("Чужая лампа")]}}),
                                      response_size=100, observed_at=observed),
            ])
            db.commit()
            before = db.scalar(select(ReviewSnapshot).where(ReviewSnapshot.account_id == "zhelezoglo"))
            original_raw = before.raw_json
            preview = backfill_review_f12_from_observations(db, account_id="zhelezoglo")
            assert preview == {"observations_scanned": 1, "feedback_ids_observed": 1,
                               "reviews_matched": 1, "reviews_restorable": 1}
            assert before.raw_json == original_raw
            applied = backfill_review_f12_from_observations(db, account_id="zhelezoglo", dry_run=False)
            assert applied["reviews_restorable"] == 1
            db.commit()
            assert backfill_review_f12_from_observations(db, account_id="zhelezoglo")["reviews_restorable"] == 0
            assert f12_projection(before.raw_json)["productInfo"]["name"] == "Лампа"
            assert before.rating == 5 and before.status_code == "visible" and before.status_source == "official"
            other = db.scalar(select(ReviewSnapshot).where(ReviewSnapshot.account_id == "darashina"))
            assert f12_projection(other.raw_json) is None
    finally:
        engine.dispose()
