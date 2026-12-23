import json

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, Chat, SyncState
from app.case_services import cache_order_from_chat, case_card_payload, review_status_details


def test_case_card_distinguishes_missing_review_from_sync_failure():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id="shop", name="Магазин «Полка»", token_env="unused"))
        db.flush()
        chat = Chat(account_id="shop", wb_chat_id="chat-1", article="100",
                    raw_json=json.dumps({"goodCard": {"rid": "order-1", "nmID": 100}}))
        db.add(chat)
        db.flush()
        cache_order_from_chat(db, chat)
        feedback = SyncState(account_id="shop", source="feedbacks", status="idle")
        products = SyncState(account_id="shop", source="products", status="error",
                             last_error="Product catalog unavailable")
        db.add_all([feedback, products])
        db.flush()
        expected_lookups = {
            "idle": "loading",
            "running": "loading",
            "partial": "partial",
            "success": "no_saved_match",
            "error": "unavailable",
        }
        for status, expected_lookup in expected_lookups.items():
            feedback.status = status
            db.flush()
            card = case_card_payload(db, chat)
            assert card["review"]["lookup"] == expected_lookup, status
        warnings = case_card_payload(db, chat)["warnings"]
    assert "Не удалось загрузить карточку товара" in " ".join(warnings)


def test_review_state_belongs_to_review():
    nested = review_status_details({"id": "review-1", "answer": {"state": "wbRu"}})
    assert nested["code"] == "unknown"
    assert nested["explicit"] is False
    assert review_status_details({"answer": {"state": "wbRu"}})["code"] == "unknown"

    for review in ({"state": "none"}, {"id": "review-1", "state": "none"}):
        status = review_status_details(review)
        assert status["label"] == "Статус не определён"
        assert status["raw"] == "none"
    assert review_status_details({"state": "wbRu"})["code"] == "visible"
