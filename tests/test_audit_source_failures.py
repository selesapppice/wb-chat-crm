"""Check how sync status and missing review data appear in a chat's case card."""

import json

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, Chat, SyncState
from app.case_services import cache_order_from_chat, case_card_payload, review_status_details


def test_source_failure_states():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id="audit", name="Магазин «Полка»", token_env="unused"))
        db.flush()
        chat = Chat(account_id="audit", wb_chat_id="audit-chat", article="100",
                    raw_json=json.dumps({"goodCard": {"rid": "audit-order", "nmID": 100}}))
        db.add(chat)
        db.flush()
        cache_order_from_chat(db, chat)
        feedback = SyncState(account_id="audit", source="feedbacks", status="idle")
        products = SyncState(account_id="audit", source="products", status="error",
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
    nested = review_status_details({"id": "audit-feedback", "answer": {"state": "wbRu"}})
    assert nested["code"] == "unknown" and nested["explicit"] is False
    absent = review_status_details({"id": "audit-feedback", "state": "none"})
    assert absent["label"] == "Статус не определён" and absent["raw"] == "none"
