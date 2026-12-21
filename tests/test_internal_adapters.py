import json

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.case_services import cache_order_from_chat, case_card_payload
from app.database import Base
from app.internal_bridge import ingest, pair
from app.models import Account, Chat, InternalWbObservation, ReturnSnapshot, ReviewSnapshot, ReviewVersion, utcnow
from app.question_repository import QuestionSnapshot


def memory_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return Session(engine, expire_on_commit=False)


def review_response(*, hidden=False):
    return {
        "data": {
            "feedbacks": [{
                "id": "feedback-1",
                "createdDate": 1_700_000_000_000,
                "valuation": 5,
                "feedbackInfo": {
                    "rid": "rid-1",
                    "isHidden": hidden,
                    "excludedFromRating": None,
                    "feedbackText": "Текст",
                    "feedbackTextPros": "Плюс",
                    "feedbackTextCons": "Минус",
                },
                "productInfo": {"nmId": 123},
                "supplierComplaints": {"feedbackComplaint": {"status": "unknown"}},
            }]
        }
    }


def event(account, supplier, source_key, host, path, method, response, *, passive=False, safe_body=None):
    return {
        "event_id": f"event-{source_key}",
        "account_id": account,
        "supplier_id": supplier,
        "source_key": source_key,
        "passive_observation": passive,
        "request": {"host": host, "path": path, "method": method, "safe_body": safe_body},
        "response": response,
    }


def test_confirmed_fetch_questions_fill_repository_without_replacing_answered_state():
    with memory_session() as session:
        session.add(Account(id="zhelezoglo", name="Z", token_env="Z"))
        session.add(QuestionSnapshot(account_id="zhelezoglo", question_id="q-old", is_answered=True,
                                     state="answered", answer_text="Ответ продавца"))
        session.commit()
        pair(session, "zhelezoglo", "sid")
        payload = event(
            "zhelezoglo", "sid", "questions_internal", "seller-reviews.wildberries.ru",
            "/ns/fa-seller-api/reviews-ext-seller-portal/api/v3/questions", "GET",
            {"data": {"questions": [
                {"id": "q-new", "createdDate": 1_700_000_000_000, "wasViewed": False,
                 "productInfo": {"nmId": 123, "name": "Товар", "supplierArticle": "A-1"},
                 "questionInfo": {"text": "Вопрос", "status": "new", "userName": "Покупатель"}},
                {"id": "q-old", "questionInfo": {"status": "new"}},
                {"id": "q-answered", "createdDate": 1_700_000_000_000,
                 "questionInfo": {"text": "Вопрос с ответом", "status": "declined"},
                 "answer": {"answerText": "Ответ WB", "createdDate": 1_700_000_100_000, "status": "new"}},
            ]}},
        )
        ingest(session, payload, allowed_hosts={"seller-reviews.wildberries.ru"}, max_bytes=200000)
        fresh = session.scalar(select(QuestionSnapshot).where(QuestionSnapshot.question_id == "q-new"))
        answered = session.scalar(select(QuestionSnapshot).where(QuestionSnapshot.question_id == "q-old"))
        from_fetch = session.scalar(select(QuestionSnapshot).where(QuestionSnapshot.question_id == "q-answered"))
        assert (fresh.nm_id, fresh.product_name, fresh.supplier_article, fresh.text) == ("123", "Товар", "A-1", "Вопрос")
        assert fresh.state == "new" and fresh.is_answered is False and fresh.was_viewed is False
        assert answered.is_answered is True and answered.state == "answered" and answered.answer_text == "Ответ продавца"
        assert from_fetch.is_answered is True and from_fetch.state == "declined"
        assert from_fetch.answer_text == "Ответ WB" and from_fetch.answer_created_at is not None
        from_fetch.answer_text = None
        session.commit()
        ingest(session, payload, allowed_hosts={"seller-reviews.wildberries.ru"}, max_bytes=200000)
        assert from_fetch.answer_text == "Ответ WB"
        assert len(session.scalars(select(InternalWbObservation)).all()) == 1


def test_confirmed_internal_review_schema_updates_snapshot_and_history():
    with memory_session() as session:
        session.add(Account(id="pobeda", name="P", token_env="P"))
        session.commit()
        pair(session, "pobeda", "sid")
        payload = event(
            "pobeda", "sid", "feedback_internal", "seller-reviews.wildberries.ru",
            "/ns/fa-seller-api/reviews-ext-seller-portal/api/v3/feedbacks", "GET", review_response(),
        )
        ingest(session, payload, allowed_hosts={"seller-reviews.wildberries.ru"}, max_bytes=200000)
        review = session.scalar(select(ReviewSnapshot))
        version = session.scalar(select(ReviewVersion))
        assert (review.feedback_id, review.rid, review.nm_id) == ("feedback-1", "rid-1", "123")
        assert (review.status_code, review.status_source, review.status_raw) == ("visible", "internal", "isHidden=false")
        assert review.original_text == "Текст" and review.current_text == "Текст"
        assert version.source == "internal" and version.rating == 5


def test_missing_internal_review_fields_do_not_erase_confirmed_values():
    with memory_session() as session:
        session.add(Account(id="pobeda", name="P", token_env="P"))
        session.add(ReviewSnapshot(
            account_id="pobeda",
            feedback_id="feedback-1",
            rid="rid-1",
            nm_id="123",
            rating=5,
            original_text="Подтверждённый текст",
            current_text="Подтверждённый текст",
            current_pros="Достоинство",
            current_cons="Недостаток",
            status="Временно скрыт",
            status_code="temporarily_hidden",
            status_source="official",
            status_explicit=True,
            status_observed_at=utcnow(),
        ))
        session.commit()
        pair(session, "pobeda", "sid")
        response = {
            "data": {"feedbacks": [{
                "id": "feedback-1",
                "feedbackInfo": {"rid": "rid-1", "isHidden": False},
                "productInfo": {"nmId": 123},
            }]},
        }
        payload = event(
            "pobeda", "sid", "feedback_internal", "seller-reviews.wildberries.ru",
            "/ns/fa-seller-api/reviews-ext-seller-portal/api/v3/feedbacks", "GET", response,
        )
        ingest(session, payload, allowed_hosts={"seller-reviews.wildberries.ru"}, max_bytes=200000)

        review = session.scalar(select(ReviewSnapshot))
        assert review.rating == 5
        assert review.current_text == "Подтверждённый текст"
        assert review.current_pros == "Достоинство"
        assert review.current_cons == "Недостаток"


def test_live_review_media_and_seller_answer_survive_partial_feedback_refresh():
    with memory_session() as session:
        session.add(Account(id="pobeda", name="P", token_env="P"))
        session.flush()
        chat = Chat(account_id="pobeda", wb_chat_id="chat-1", buyer_name="B", raw_json=json.dumps({"goodCard": {"rid": "rid-1"}}))
        session.add(chat)
        session.flush()
        cache_order_from_chat(session, chat)
        session.commit()
        pair(session, "pobeda", "sid")
        response = review_response()
        item = response["data"]["feedbacks"][0]
        item["feedbackInfo"]["photos"] = [{"fullSizeUrl": "//basket.wbbasket.ru/photo.jpg", "thumbUrl": "//basket.wbbasket.ru/thumb.jpg"}]
        item["feedbackInfo"]["video"] = {"link": "https://basket.wbbasket.ru/video.mp4", "durationSec": 9}
        item["answer"] = {"answerText": "Ответ продавца", "status": "shown", "updatedDate": 1_700_000_000_000}
        ingest(session, event(
            "pobeda", "sid", "feedback_internal", "seller-reviews.wildberries.ru",
            "/ns/fa-seller-api/reviews-ext-seller-portal/api/v3/feedbacks/complaints", "GET", response,
        ), allowed_hosts={"seller-reviews.wildberries.ru"}, max_bytes=200000)
        partial = review_response()
        partial["data"]["feedbacks"][0]["feedbackInfo"].pop("photos", None)
        ingest(session, event(
            "pobeda", "sid", "feedback_internal", "seller-reviews.wildberries.ru",
            "/ns/fa-seller-api/reviews-ext-seller-portal/api/v3/feedbacks", "GET", partial,
        ), allowed_hosts={"seller-reviews.wildberries.ru"}, max_bytes=200000)
        card = case_card_payload(session, chat, demo=False)
        assert card["review"]["seller_answer"]["text"] == "Ответ продавца"
        assert card["review"]["seller_answer"]["status"] == "shown"
        assert card["review"]["media"]["photos"][0]["fullSizeUrl"].endswith("photo.jpg")
        assert card["review"]["media"]["video"]["durationSec"] == 9


def test_internal_archive_return_is_always_read_only_and_exactly_linked_by_rid():
    with memory_session() as session:
        session.add(Account(id="pobeda", name="P", token_env="P"))
        session.flush()
        chat = Chat(
            account_id="pobeda", wb_chat_id="chat-1", buyer_name="B", article="123",
            raw_json=json.dumps({"goodCard": {"rid": "rid-1", "nmID": 123}}),
        )
        session.add(chat)
        session.flush()
        cache_order_from_chat(session, chat)
        session.commit()
        pair(session, "pobeda", "sid")
        response = {"result": {"claims": [{
            "ID": "claim-1", "srID": "rid-1", "nmID": 123, "status": 7, "statusEx": 2,
            "actions": ["approve2", "reject1"], "userComment": "Причина", "price": 1500,
            "actionReason": 4, "userReasonID": 8, "wbComment": "Комментарий WB",
            "photos": ["//claim-basket-01.wbbasket.ru/photo.jpg"],
        }]}}
        payload = event(
            "pobeda", "sid", "return_archive_internal", "seller.wildberries.ru",
            "/ns/api/suppliers-product-checking/api/v2/claims/getClaimsObjects", "POST", response,
            passive=True, safe_body={"params": {"claimIDs": ["claim-1"]}},
        )
        ingest(session, payload, allowed_hosts={"seller.wildberries.ru"}, max_bytes=200000)
        snapshot = session.scalar(select(ReturnSnapshot))
        assert snapshot.source == "internal_archive" and snapshot.read_only is True
        card = case_card_payload(session, chat, demo=False)
        claim = card["return"]
        assert claim["source"] == "internal_archive" and claim["read_only"] is True
        assert claim["linked_numbers"] == ["claim-1"]
        assert claim["linked_claims"] == [{"request_number": "claim-1", "created_at": None}]
        assert claim["deadline_warning"] is None
        assert card["case_context"]["return_actions"] == []
        assert card["case_context"]["return_is_actionable"] is False
        assert card["case_context"]["return_action_reason"] == 4
        assert card["case_context"]["return_reason_code"] == 8
        assert card["case_context"]["return_wb_comment"] == "Комментарий WB"
        assert card["case_context"]["return_photos"] == ["//claim-basket-01.wbbasket.ru/photo.jpg"]


def test_internal_return_never_downgrades_existing_official_claim():
    with memory_session() as session:
        session.add(Account(id="pobeda", name="P", token_env="P"))
        session.add(ReturnSnapshot(
            account_id="pobeda", request_number="claim-1", rid="rid-1", status="Официальная",
            source="official", read_only=False, raw_json='{"actions":["approve2"]}',
        ))
        session.commit()
        pair(session, "pobeda", "sid")
        response = {"result": {"claims": [{"ID": "claim-1", "srID": "rid-1", "status": 9}]}}
        payload = event(
            "pobeda", "sid", "return_archive_internal", "seller.wildberries.ru",
            "/ns/api/suppliers-product-checking/api/v2/claims/getClaimsObjects", "POST", response,
            passive=True, safe_body={"params": {"claimIDs": ["claim-1"]}},
        )
        ingest(session, payload, allowed_hosts={"seller.wildberries.ru"}, max_bytes=200000)
        snapshot = session.scalar(select(ReturnSnapshot))
        assert (snapshot.status, snapshot.source, snapshot.read_only) == ("Официальная", "official", False)


def test_case_card_reports_latest_explicit_cross_source_status_conflict():
    with memory_session() as session:
        session.add(Account(id="pobeda", name="P", token_env="P"))
        session.flush()
        chat = Chat(account_id="pobeda", wb_chat_id="chat-1", buyer_name="B", raw_json=json.dumps({"goodCard": {"rid": "rid-1"}}))
        session.add(chat)
        session.flush()
        cache_order_from_chat(session, chat)
        review = ReviewSnapshot(
            account_id="pobeda", feedback_id="f1", rid="rid-1", status="Виден",
            status_code="visible", status_source="internal", status_explicit=True,
        )
        session.add(review)
        session.flush()
        session.add_all([
            ReviewVersion(review_id=review.id, content_hash="a" * 64, source="official", status="Временно скрыт", captured_at=utcnow()),
            ReviewVersion(review_id=review.id, content_hash="b" * 64, source="internal", status="Виден", captured_at=utcnow()),
        ])
        session.commit()
        conflicts = case_card_payload(session, chat, demo=False)["review"]["conflicts"]
        assert {item["source"] for item in conflicts} == {"official", "internal"}
