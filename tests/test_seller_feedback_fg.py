"""Parity checks for Rating 2.0's Seller review F/G calculation."""

import pytest

from app.seller_feedback_fg import SellerFeedbackFG, has_exclusion_value


def feedback(rid, article="123", valuation=5, created=1, **info):
    return {
        "id": f"id-{rid}", "createdDate": created,
        "productInfo": {"wbArticle": article}, "valuation": valuation,
        "feedbackInfo": {"rid": rid, **info},
    }


def test_f_g_deduplicates_both_answer_states_and_excludes_explicit_flags():
    counter = SellerFeedbackFG("123")
    first = {"data": {"feedbacks": [
        feedback("one", valuation=5),
        feedback("two", valuation=4, excludedFromRating=["notProduct"]),
        feedback("foreign", article="456"),
    ], "pages": {"next": "next-page"}}}
    assert counter.add_page(first, answered=False) == "next-page"
    with pytest.raises(ValueError, match="has_next_page"):
        counter.finish_state(answered=False)
    assert counter.add_page({"feedbacks": [
        feedback("one", valuation=1, created=2),
        feedback("three", valuation=3, excludeFromRating="notProduct"),
        feedback("four", valuation=0),
    ], "pages": {}}, answered=False) == ""
    counter.finish_state(answered=False)
    assert counter.add_page({"result": {"feedbacks": [
        feedback("one", valuation=2, created=1),
        feedback("five", valuation="2"),
    ], "pages": {}}}, answered=True) == ""
    counter.finish_state(answered=True)
    result = counter.result()
    assert result.complete is True
    assert result.total_count == 5
    assert result.counted_count == 2
    assert result.stars == {1: 1, 2: 1, 3: 0, 4: 0, 5: 0}
    assert result.pages == 3 and result.unanswered_pages == 2 and result.answered_pages == 1
    assert result.fetched == 8 and result.matched_nm_id == 7 and result.deduped == 2
    assert result.excluded_by_rating == 1
    assert result.excluded_by_reason == 1
    assert result.excluded_by_valuation == 1


def test_f_g_requires_both_states_and_valid_response():
    counter = SellerFeedbackFG("123")
    with pytest.raises(ValueError, match="response_error"):
        counter.add_page({"error": True, "data": {"feedbacks": []}}, answered=False)
    with pytest.raises(ValueError, match="list_missing"):
        counter.add_page({"data": {"count": 0}}, answered=False)
    with pytest.raises(ValueError, match="item_invalid"):
        counter.add_page({"feedbacks": ["not-a-review"]}, answered=False)
    assert counter.add_page({"feedbacks": []}, answered=False) == ""
    counter.finish_state(answered=False)
    assert counter.result().complete is False
    with pytest.raises(ValueError, match="already_finished"):
        counter.add_page({"feedbacks": []}, answered=False)
    with pytest.raises(ValueError, match="no_pages"):
        counter.finish_state(answered=True)


def test_f_g_cursor_uses_rating_2_pagination_precedence_across_envelopes():
    counter = SellerFeedbackFG("123")
    assert counter.add_page({
        "data": {"feedbacks": [feedback("one")]},
        "result": {"pages": {"next": "result-next"}},
    }, answered=False) == "result-next"
    with pytest.raises(ValueError, match="has_next_page"):
        counter.finish_state(answered=False)
    assert counter.add_page({
        "feedbacks": [],
        "pages": {"next": "top-next"},
        "data": {"pages": {"next": "data-next"}},
    }, answered=False) == "top-next"


@pytest.mark.parametrize("pages", [[], "invalid", {"next": {}}, {"next": False}, {"next": "  "}])
def test_invalid_pagination_cannot_finish_a_rating_walk(pages):
    counter = SellerFeedbackFG("123")
    with pytest.raises(ValueError):
        counter.add_page({"feedbacks": [feedback("one")], "pages": pages}, answered=False)
    with pytest.raises(ValueError, match="no_pages"):
        counter.finish_state(answered=False)
    assert not counter.result().complete


def test_f_g_fallback_identity_is_one_way_and_exclusion_semantics_match_rating():
    counter = SellerFeedbackFG("123")
    no_ids = {"productInfo": {"wbArticle": "123"}, "valuation": True,
              "createdDate": 10, "feedbackInfo": {"userName": "private-name", "feedbackText": "private-text"}}
    counter.add_page({"feedbacks": [no_ids, dict(no_ids)]}, answered=False)
    counter.finish_state(answered=False)
    counter.add_page({"feedbacks": []}, answered=True)
    counter.finish_state(answered=True)
    result = counter.result()
    assert result.total_count == 1 and result.counted_count == 0
    assert "private-name" not in repr(counter) and "private-text" not in repr(counter)
    assert has_exclusion_value([]) is False
    assert has_exclusion_value("") is False
    assert has_exclusion_value("notProduct") is True
    assert has_exclusion_value({"reason": "x"}) is True
