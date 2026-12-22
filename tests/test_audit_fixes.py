from app.case_services import review_status_details


def test_review_state_belongs_to_review():
    assert review_status_details({"answer": {"state": "wbRu"}})["code"] == "unknown"
    result = review_status_details({"state": "none"})
    assert result["label"] == "Статус не определён"
    assert result["raw"] == "none"
    assert review_status_details({"state": "wbRu"})["code"] == "visible"
