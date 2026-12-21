import asyncio
import json
from datetime import timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import case_services
from app.case_services import (
    cache_order_from_chat,
    case_card_payload,
    normalise_return_actions,
    normalise_review_status,
    review_status_details,
)
from app.config import Settings
from app.database import Base
from app.models import (
    Account,
    Chat,
    OrderSnapshot,
    ProductSnapshot,
    ReturnHistorySnapshot,
    ReturnSnapshot,
    ReviewSnapshot,
    ReviewVersion,
    SyncState,
    utcnow,
)
from app.wb_case_client import feedback_items, order_items, return_claim_items, sale_items


def test_case_card_uses_only_cached_product_order_and_review():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        session.add(Account(id="zhelezoglo", name="ИП Тестовый Б. Б.", token_env="TOKEN"))
        session.flush()
        chat = Chat(
            account_id="zhelezoglo",
            wb_chat_id="chat-1",
            buyer_name="Ирина",
            article="861519993",
            product="Пила",
            raw_json=json.dumps({
                "goodCard": {
                    "rid": "order-rid-1",
                    "nmID": 861519993,
                    "price": 2890,
                    "priceCurrency": "RUB",
                }
            }),
        )
        session.add(chat)
        session.flush()
        order = cache_order_from_chat(session, chat)
        order.status = "confirm"
        order.sale_model = "FBS"
        session.add(ProductSnapshot(
            account_id="zhelezoglo",
            nm_id="861519993",
            card_json=json.dumps({"nm_id": 861519993, "title": "Цепная пила", "dimensions": {}, "characteristics": []}),
            price_json=json.dumps({"currency": "RUB", "discounted_price": 2490, "sizes": []}),
        ))
        session.add(ReviewSnapshot(
            account_id="zhelezoglo",
            feedback_id="feedback-1",
            rid="order-rid-1",
            nm_id="861519993",
            status="Виден",
            rating=4,
            original_text="Первый текст",
            current_text="Дополненный текст",
        ))
        session.commit()

        payload = case_card_payload(session, chat)

    assert payload["diagnostics"] == {"cached": True, "network_requests": 0}
    assert payload["card"]["title"] == "Цепная пила"
    assert payload["chat_context"]["rid"] == "order-rid-1"
    assert payload["chat_context"]["status"] == "confirm"
    assert payload["case_context"]["review_rating"] == 4
    assert payload["case_context"]["original_review"] == "Первый текст"
    assert payload["case_context"]["current_review"] == "Дополненный текст"
    assert payload["review"]["status_code"] == "unknown"
    assert payload["review"]["status_label"] == "Статус не определён"
    assert payload["order"]["blocks"]["chat_order"]["source"] == "chat"
    assert payload["order"]["blocks"]["product"]["source"] == "wb"


def test_demo_review_never_claims_an_unconfirmed_visible_status():
    chat = Chat(account_id="zhelezoglo", wb_chat_id="demo", is_demo=True, review_status="Виден")
    payload = case_services.demo_case_card(chat)
    assert payload["review"]["status_code"] == "unknown"
    assert payload["review"]["status_explicit"] is False
    assert payload["case_context"]["review_status"] == "Статус не определён"


def test_chat_review_preserves_selected_id_and_requires_one_verified_pair():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all([Account(id=a, name=a, token_env="TEST") for a in ("one", "two")])
        chat = Chat(account_id="one", wb_chat_id="chat", raw_json='{"goodCard":{"rid":"exact"}}')
        now = utcnow()
        original = ReviewSnapshot(account_id="one", feedback_id="first", rid="exact", rating=2, current_text="Первый",
                                  updated_at=now, raw_json=json.dumps({"id": "first", "childFeedbackId": "next",
                                      "feedbackInfo": {"excludeFromRating": "original-code",
                                                       "excludedFromRating": ["original-code", "extra-code"]},
                                      "supplierComplaints": {"feedbackComplaint": {"status": "review"}}}))
        supplement = ReviewSnapshot(account_id="one", feedback_id="next", rid="exact", rating=5, current_text="Следующий",
                                    current_cons="Недостаток", updated_at=now-timedelta(days=1),
                                    raw_json=json.dumps({"id": "next", "parentFeedbackId": "first", "_f12_observation": {
                                        "source": "seller_internal_fetch", "feedbackInfo": {"excludeFromRating": None, "excludedFromRating": ["child-code"]},
                                        "supplierComplaints": {"feedbackComplaint": {"status": "child-status"}}}}))
        session.add_all([chat, original, supplement,
                         ReviewSnapshot(account_id="two", feedback_id="first", rid="exact",
                                        raw_json='{"feedbackInfo":{"excludeFromRating":"other-cabinet"}}'),
                         ReviewSnapshot(account_id="two", feedback_id="next", rid="exact", current_text="Другой кабинет")])
        session.commit()
        case = case_card_payload(session, chat)
        review = case["review"]
        assert review["feedback_id"] == "first"
        assert (review["complaint_status_raw"], review["rating_exclusion_raw"]) == (
            "review", ["original-code", "extra-code"])
        assert case["case_context"]["review_rating"] == 2
        assert review["first_saved_version"] == "Первый"
        assert review["current_version"] == "Следующий\n\nНедостатки: Недостаток"
        assert review["version_details"]["first_version"]["kind"] == "wb_original"
        assert review["version_details"]["current_version"]["source_feedback_id"] == "next"
        assert review["version_details"]["current_version"]["rating"] == 5

        supplement.updated_at = now + timedelta(hours=1)
        session.commit()
        selected_child = case_card_payload(session, chat)["review"]
        assert selected_child["feedback_id"] == "next"
        assert (selected_child["complaint_status_raw"], selected_child["rating_exclusion_raw"]) == (
            "child-status", ["child-code"])

        supplement.raw_json = json.dumps({"id": "next", "parentFeedbackId": "first",
            "feedbackInfo": {"excludeFromRating": "", "excludedFromRating": []},
            "supplierComplaints": {"feedbackComplaint": {"status": "unknown"}}})
        session.commit()
        empty = case_card_payload(session, chat)["review"]
        assert empty["rating_exclusion_raw"] is None
        assert empty["complaint_status_raw"] == "unknown" and empty["status_code"] == "unknown"

        session.add(ReviewSnapshot(account_id="one", feedback_id="independent", rid="exact", current_text="Другой отзыв"))
        session.commit()
        ambiguous = case_card_payload(session, chat)["review"]
        assert ambiguous["feedback_id"] is None and ambiguous["current_version"] is None
        assert ambiguous["complaint_status_raw"] is None and ambiguous["rating_exclusion_raw"] is None
        assert set(ambiguous["candidate_feedback_ids"]) == {"first", "next", "independent"}


def test_chat_return_choice_is_exact_and_keeps_cabinets_separate():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([Account(id=a, name=a, token_env="TEST") for a in ("one", "two")])
        chat = Chat(account_id="one", wb_chat_id="buyer", raw_json='{"goodCard":{"rid":"exact"}}')
        db.add(chat)
        db.add_all([
            ReturnSnapshot(account_id=a, request_number=n, rid=r, raw_json=json.dumps({"description": label}))
            for a, n, r, label in [
                ("one", "A", "exact", "Первая"), ("one", "B", "exact", "Вторая"),
                ("two", "A", "exact", "Чужая"), ("one", "C", "other-order", "Другой заказ"),
            ]
        ])
        db.commit()
        card = case_card_payload(db, chat)
        assert set(card["return"]["linked_numbers"]) == {"A", "B"}
        assert card["case_context"]["return_request_number"] is None
        chosen = case_card_payload(db, chat, return_number="B")
        assert chosen["case_context"]["return_description"] == "Вторая"
        assert case_card_payload(db, chat, return_number="C")["case_context"]["return_request_number"] is None
    engine.dispose()


def test_order_is_never_linked_to_chat_only_by_nm_id():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        session.add(Account(id="zhelezoglo", name="ИП Тестовый Б. Б.", token_env="TOKEN"))
        session.flush()
        chat = Chat(
            account_id="zhelezoglo",
            wb_chat_id="chat-without-rid",
            article="861519993",
            raw_json=json.dumps({"goodCard": {"nmID": 861519993}}),
        )
        session.add(chat)
        session.add(OrderSnapshot(
            account_id="zhelezoglo",
            rid="different-purchase-rid",
            nm_id="861519993",
            order_id="must-not-leak",
            status="complete",
            source="official",
        ))
        session.commit()

        payload = case_card_payload(session, chat, demo=False)

    assert payload["chat_context"]["order_id"] is None
    assert payload["chat_context"]["status"] is None
    assert payload["chat_context"]["rid"] is None
    assert "WB не передал rid заказа в этом чате" in payload["warnings"]


def test_review_status_mapping_is_human_readable():
    assert normalise_review_status({"status": "temporarily_hidden"}) == "Временно скрыт"
    assert normalise_review_status({"status": "complaint_approved"}) == "Жалоба одобрена"
    assert normalise_review_status({"deletedByUser": True}) == "Удалён пользователем"
    assert normalise_review_status({"state": "wbRu"}) == "Виден"
    assert normalise_review_status({"id": "present-but-no-status"}) == "Статус не определён"
    internal = review_status_details({"status": "excluded"}, source="internal")
    assert internal == {"code": "excluded", "label": "Исключён", "raw": "excluded", "source": "internal", "explicit": True}


def test_case_api_shape_parsers_accept_official_wrappers():
    assert feedback_items({"data": {"feedbacks": [{"id": "f1"}]}}) == [{"id": "f1"}]
    orders, next_value = order_items({"orders": [{"id": 1}], "next": 25})
    assert orders == [{"id": 1}]
    assert next_value == 25
    assert return_claim_items({"claims": [{"id": "claim-1"}]}) == [{"id": "claim-1"}]
    assert return_claim_items({"data": {"claims": [{"id": "claim-2"}]}}) == [{"id": "claim-2"}]
    assert sale_items({"result": [{"saleID": "R1"}]}) == [{"saleID": "R1"}]


def test_return_actions_accept_strings_and_objects_without_guessing_codes():
    result = normalise_return_actions({
        "actions": [
            "approvecc1",
            {"action": "rejectcustom", "title": "Отклонить со своей причиной"},
            {"code": "approvecc1", "label": "Дубль"},
        ]
    })

    assert result == [
        {"code": "approvecc1", "label": "approvecc1"},
        {"code": "rejectcustom", "label": "Отклонить со своей причиной"},
    ]


def test_feedback_sync_preserves_first_seen_version(monkeypatch):
    # Data-merging test with a fake provider; quota refusal has independent regression coverage.
    monkeypatch.setattr("app.wb_case_client.wb_quota_tier", lambda _: "personal")
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    payload = [{
        "id": "feedback-1",
        "srid": "rid-1",
        "text": "Первоначальный отзыв",
        "pros": "Работает",
        "cons": "",
        "productValuation": 4,
        "state": "wbRu",
        "productDetails": {"nmId": 123},
    }]

    class FakeCaseClient:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def list_feedback_page(self, *, answered, **_):
            return [] if answered else payload

    monkeypatch.setattr(case_services, "WBCaseClient", FakeCaseClient)
    settings = Settings(_env_file=None, app_mode="live", feedback_cache_minutes=1)
    with Session(engine, expire_on_commit=False) as session:
        session.add(Account(id="pobeda", name="ИП Учебный В. В.", token_env="TOKEN"))
        session.flush()
        chat = Chat(
            account_id="pobeda",
            wb_chat_id="chat-1",
            buyer_name="Анна",
            article="123",
            raw_json=json.dumps({"goodCard": {"rid": "rid-1", "nmID": 123}}),
        )
        session.add(chat)
        session.flush()
        cache_order_from_chat(session, chat)
        session.commit()

        asyncio.run(case_services.sync_feedback_cache(session, settings, "pobeda", "token"))
        payload[0]["text"] = "Дополненный отзыв"
        state = session.query(SyncState).filter_by(account_id="pobeda", source="feedbacks").one()
        state.last_sync_at = utcnow() - timedelta(minutes=2)
        session.commit()
        asyncio.run(case_services.sync_feedback_cache(session, settings, "pobeda", "token"))

        # Отсутствие статуса в более свежем ответе не стирает подтверждённое состояние.
        payload[0].pop("state")
        state.last_sync_at = utcnow() - timedelta(minutes=2)
        session.commit()
        asyncio.run(case_services.sync_feedback_cache(session, settings, "pobeda", "token"))
        assert session.query(ReviewSnapshot).one().status_code == "visible"

        # Новое явное состояние сохраняется отдельной неизменяемой версией.
        payload[0]["state"] = "temporarily_hidden"
        state = session.query(SyncState).filter_by(account_id="pobeda", source="feedbacks").one()
        state.last_sync_at = utcnow() - timedelta(minutes=2)
        session.commit()
        asyncio.run(case_services.sync_feedback_cache(session, settings, "pobeda", "token"))

        review = session.query(ReviewSnapshot).one()
        versions = session.query(ReviewVersion).order_by(ReviewVersion.id).all()
        assert review.original_text == "Первоначальный отзыв"
        assert review.current_text == "Дополненный отзыв"
        assert review.status_code == "temporarily_hidden"
        assert len(versions) == 4


def test_return_sync_links_claim_to_chat_by_srid(monkeypatch):
    # Data-merging test with a fake provider; quota refusal has independent regression coverage.
    monkeypatch.setattr("app.wb_case_client.wb_quota_tier", lambda _: "personal")
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)

    class FakeCaseClient:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def list_return_claims(self, *, is_archive, max_items=1000):
            if is_archive:
                return []
            return [{
                "id": "claim-1",
                "srid": "rid-1",
                "nmId": 123,
                "reason": "Не хватает детали",
                "createdAt": "2026-08-20T10:00:00Z",
                "actions": ["approvecc1", "rejectcustom"],
            }]

    monkeypatch.setattr(case_services, "WBCaseClient", FakeCaseClient)
    settings = Settings(_env_file=None, app_mode="live", return_cache_minutes=1)
    with Session(engine, expire_on_commit=False) as session:
        session.add(Account(id="pobeda", name="ИП Учебный В. В.", token_env="TOKEN"))
        session.flush()
        chat = Chat(
            account_id="pobeda",
            wb_chat_id="chat-return",
            buyer_name="Анна",
            article="123",
            raw_json=json.dumps({"goodCard": {"rid": "rid-1", "nmID": 123}}),
        )
        session.add(chat)
        session.flush()
        cache_order_from_chat(session, chat)
        session.commit()

        result = asyncio.run(case_services.sync_return_cache(session, settings, "pobeda", "token"))
        card = case_card_payload(session, chat)

        assert result == {"returns": 1, "changed": True}
        assert session.query(ReturnSnapshot).one().rid == "rid-1"
        assert card["case_context"]["return_request_number"] == "claim-1"
        assert card["case_context"]["return_description"] == "Не хватает детали"
        assert card["case_context"]["return_is_actionable"] is True


def test_historical_return_is_linked_by_srid_without_actions(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)

    class FakeCaseClient:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def list_sales(self, *, date_from):
            assert date_from
            return [
                {
                    "saleID": "S-sale",
                    "srid": "rid-1",
                    "nmId": 123,
                    "date": "2026-06-01T10:00:00Z",
                    "finishedPrice": 1990,
                    "lastChangeDate": "2026-06-01T10:00:01Z",
                },
                {
                    "saleID": "R-return",
                    "srid": "rid-1",
                    "nmId": 123,
                    "date": "2026-06-12T12:30:00Z",
                    "finishedPrice": -1990,
                    "lastChangeDate": "2026-06-12T12:30:01Z",
                },
            ]

    monkeypatch.setattr(case_services, "WBCaseClient", FakeCaseClient)
    settings = Settings(_env_file=None, app_mode="live", return_history_cache_minutes=1)
    with Session(engine, expire_on_commit=False) as session:
        session.add(Account(id="pobeda", name="ИП Учебный В. В.", token_env="TOKEN"))
        session.flush()
        chat = Chat(
            account_id="pobeda",
            wb_chat_id="chat-old-return",
            buyer_name="Александра",
            article="123",
            raw_json=json.dumps({"goodCard": {"rid": "rid-1", "nmID": 123}}),
        )
        session.add(chat)
        session.flush()
        cache_order_from_chat(session, chat)
        session.commit()

        result = asyncio.run(case_services.sync_return_history_cache(session, settings, "pobeda", "token"))
        card = case_card_payload(session, chat)

        assert result["return_history"] == 1
        assert session.query(ReturnHistorySnapshot).count() == 1
        context = card["case_context"]
        assert context["return_request_number"] is None
        assert context["return_operation_id"] == "R-return"
        assert context["return_status"] == "Возврат зафиксирован в отчёте WB"
        assert context["return_amount"] == 1990
        assert context["return_currency"] is None
        event = session.query(ReturnHistorySnapshot).one()
        event.currency = "RUB"
        session.commit()
        assert case_card_payload(session, chat)["case_context"]["return_currency"] is None
        assert case_services._history_price({"forPay": 1790, "totalPrice": 2112}) == (None, None)
        assert case_services._history_price({"finishedPrice": -240, "currencyCode": 398}) == (240, "KZT")
        assert context["return_actions"] == []
        assert context["return_is_actionable"] is False


def test_full_claim_takes_priority_over_historical_return():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        session.add(Account(id="pobeda", name="ИП Учебный В. В.", token_env="TOKEN"))
        session.flush()
        chat = Chat(
            account_id="pobeda",
            wb_chat_id="chat-priority",
            buyer_name="Анна",
            article="123",
            raw_json=json.dumps({"goodCard": {"rid": "rid-1", "nmID": 123}}),
        )
        session.add(chat)
        session.flush()
        cache_order_from_chat(session, chat)
        session.add(ReturnHistorySnapshot(
            account_id="pobeda",
            sale_id="R-old",
            rid="rid-1",
            nm_id="123",
            amount=1500,
            currency="RUB",
        ))
        session.add(ReturnSnapshot(
            account_id="pobeda",
            request_number="claim-current",
            rid="rid-1",
            status="Ожидает решения",
            raw_json=json.dumps({"id": "claim-current", "srid": "rid-1", "actions": ["approvecc1"]}),
        ))
        session.commit()

        context = case_card_payload(session, chat)["case_context"]

        assert context["return_request_number"] == "claim-current"
        assert context["return_operation_id"] is None
        assert context["return_source"] == "Заявки покупателей WB"
        assert context["return_is_actionable"] is True
