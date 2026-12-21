from datetime import datetime, timedelta, timezone

import pytest

from app.review_f12 import f12_projection, merge_internal_review_raw, merge_official_review_raw


FIRST = datetime(2026, 12, 1, 15, tzinfo=timezone.utc)
INITIAL = {"id": "feedback", "productInfo": {"nmId": 123, "name": "Лампа"},
           "feedbackInfo": {"rid": "order-1", "isHidden": True}}


@pytest.mark.parametrize("links", [{}, {"childFeedbackId": "child"}])
def test_sparse_fetch_keeps_rid_observation_across_api_refresh(links):
    raw = merge_internal_review_raw({}, {**INITIAL, **links}, FIRST)
    for i, info in enumerate(({"isHidden": False}, {"rid": None, "isHidden": False}), 1):
        at = FIRST + timedelta(hours=i)
        raw = merge_internal_review_raw(raw, {"id": "feedback", "productInfo": {"nmId": "123"},
                                              "feedbackInfo": info}, at)
        raw = merge_official_review_raw(raw, {"id": "feedback", "productDetails": {"nmId": 123}})
        saved = f12_projection(raw)
        assert saved["observed_at"] == at.isoformat()
        assert saved["rid_observed_at"] == FIRST.isoformat()
        assert saved["rid"] == saved["feedbackInfo"]["rid"] == "order-1"
        assert saved["feedbackInfo"]["isHidden"] is False
        assert saved.get("childFeedbackId") == links.get("childFeedbackId")


@pytest.mark.parametrize("intermediate", [False, True])
def test_prior_rid_cannot_follow_a_different_article(intermediate):
    raw = merge_internal_review_raw({}, INITIAL, FIRST)
    if intermediate:
        raw = merge_internal_review_raw(raw, {"feedbackInfo": {"isHidden": False}}, FIRST + timedelta(hours=1))
        assert f12_projection(raw)["rid"] == "order-1"
    raw = merge_internal_review_raw(raw, {"productInfo": {"nmId": 456}}, FIRST + timedelta(hours=2))
    saved = f12_projection(raw)
    assert saved["rid"] is None and "rid" not in saved["feedbackInfo"]
    assert "rid_observed_at" not in saved


def test_explicit_rid_is_not_replaced_by_retained_rid():
    raw = merge_internal_review_raw({}, INITIAL, FIRST)
    raw = merge_internal_review_raw(raw, {"feedbackInfo": {"isHidden": False}}, FIRST + timedelta(hours=1))
    new_at = FIRST + timedelta(hours=2)
    raw = merge_internal_review_raw(raw, {"feedbackInfo": {"rid": "order-2"}}, new_at)
    saved = f12_projection(raw)
    assert saved["rid"] == saved["feedbackInfo"]["rid"] == "order-2"
    assert saved["observed_at"] == new_at.isoformat()
    assert "rid_observed_at" not in saved


def test_inconsistent_prior_rid_is_not_copied():
    raw = {"_f12_observation": {"source": "seller_internal_fetch", "observed_at": FIRST.isoformat(),
                                "rid": "order-1", "feedbackInfo": {"rid": "order-2"}}}
    new = merge_internal_review_raw(raw, {"feedbackInfo": {"isHidden": False}}, FIRST + timedelta(hours=1))
    assert f12_projection(new)["rid"] is None
    assert f12_projection(new)["feedbackInfo"] == {"isHidden": False}
