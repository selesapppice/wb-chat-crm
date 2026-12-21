import asyncio
from datetime import datetime, timedelta, timezone
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import case_services
from app.config import Settings
from app.database import Base
from app.internal_adapters import _apply_reviews
from app.models import (
    Account, Chat, OfficialOrderFeedSnapshot, OrderFeedSnapshot, OrderSnapshot,
    ProductSnapshot, ReturnHistorySnapshot, ReturnSnapshot, ReviewSnapshot, ReviewVersion, utcnow,
)
from app.review_f12 import f12_projection, merge_internal_review_raw, merge_official_review_raw
from app.workspace_modules import workspace_reviews


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for account in ("zhelezoglo", "darashina"):
            session.add(Account(id=account, name=account, token_env="TEST"))
        session.commit()
        yield session
    engine.dispose()


def card(db, feedback_id, account="zhelezoglo"):
    return workspace_reviews(db=db, account_id=account, feedback_id=feedback_id)["items"][0]


def test_versions_use_real_endpoints_and_publication_date(db):
    seen = datetime(2026, 12, 1)
    publication = datetime(2026, 11, 20)
    review = ReviewSnapshot(account_id="zhelezoglo", feedback_id="changed", review_created_at=publication,
                            last_seen_at=seen + timedelta(days=3), rating=4, current_cons="Теперь тихо")
    db.add(review)
    db.flush()
    for day, rating, text, cons in [(0, 1, "Сначала", "Шумит"), (1, 2, "Промежуточный", "Ещё шумит"),
                                     (2, 4, "После замены", "Теперь тихо")]:
        db.add(ReviewVersion(review_id=review.id, content_hash=str(day), captured_at=seen + timedelta(days=day),
                             rating=rating, text=text, pros="Внешний вид" if day == 2 else None, cons=cons))
    db.commit()
    item = card(db, "changed")
    assert item["first_version"] == {"kind": "first_seen", "observed_at": seen.isoformat(),
                                      "text": "Сначала", "pros": None, "cons": "Шумит", "rating": 1}
    assert item["current_version"] == {"kind": "current", "observed_at": (seen + timedelta(days=3)).isoformat(),
                                        "rating": 4, "text": "После замены", "pros": "Внешний вид", "cons": "Теперь тихо"}
    assert item["created_at"] == publication.isoformat()
    assert "Промежуточный" not in json.dumps(item, ensure_ascii=False)
    # Hash deduplication reuses an older version on reversion. The snapshot wins.
    review.current_text, review.rating = "Сначала", 1
    db.commit()
    assert card(db, "changed")["current_version"]["text"] == "Сначала"


def test_only_snapshot_distinguishes_saved_copy_original_wb_and_unknown(db):
    review = ReviewSnapshot(account_id="zhelezoglo", feedback_id="snap", current_text="Сегодня", rating=4,
                            original_pros="Записано CRM", original_text="Раньше")
    db.add(review)
    db.commit()
    first = card(db, "snap")["first_version"]
    assert (first["kind"], first["text"], first["pros"], first["rating"]) == (
        "first_seen", "Раньше", "Записано CRM", None)
    review.raw_json = merge_official_review_raw({}, {"id": "snap", "originalReviewText": "В момент публикации"})
    review.raw_json = merge_official_review_raw(review.raw_json, {"id": "snap", "cons": "Есть минус"})
    db.commit()
    item = card(db, "snap")
    assert item["first_version"] == {"kind": "wb_original", "observed_at": None, "rating": None,
                                      "text": "В момент публикации", "pros": None, "cons": None}
    assert item["cons"] == "Есть минус"
    db.add(ReviewSnapshot(account_id="zhelezoglo", feedback_id="unknown", current_text="Единственный текст", rating=5))
    db.commit()
    assert card(db, "unknown")["first_version"]["kind"] == "unavailable"


def test_exact_cabinet_rid_and_no_guessed_link(db):
    for account, number in (("zhelezoglo", "1"), ("darashina", "2")):
        chat = Chat(account_id=account, wb_chat_id="duplicate")
        db.add(chat)
        db.flush()
        db.add_all([
            ReviewSnapshot(account_id=account, feedback_id="same", rid="R", nm_id="42"),
            OrderSnapshot(account_id=account, rid="R", order_id=number, chat_id=chat.id),
            ReturnSnapshot(account_id=account, rid="R", request_number=f"claim-{number}", status="review"),
            ReturnHistorySnapshot(account_id=account, rid="R", sale_id="same", amount=int(number)),
            ProductSnapshot(account_id=account, nm_id="42", card_json=json.dumps({"title": account})),
        ])
    db.add_all([
        ReviewSnapshot(account_id="zhelezoglo", feedback_id="unproven", rid="different", nm_id="42"),
        OrderFeedSnapshot(account_id="zhelezoglo", feed_order_id="different", product_id_raw="42"),
        ReviewSnapshot(account_id="zhelezoglo", feedback_id="conflict", rid="R", raw_json='{"srid":"different"}'),
        ReviewSnapshot(account_id="zhelezoglo", feedback_id="official", raw_json='{"srid":"official-rid"}'),
        OfficialOrderFeedSnapshot(account_id="zhelezoglo", srid="official-rid", status="buyout"),
        ReviewSnapshot(account_id="zhelezoglo", feedback_id="raw-price", rid="m"),
        OrderSnapshot(account_id="zhelezoglo", rid="m", source="marketplace", currency="RUB", order_price=10000,
                      raw_json='{"order":{"price":10000}}'),
    ])
    db.commit()
    for account, number in (("zhelezoglo", "1"), ("darashina", "2")):
        item = card(db, "same", account)
        assert item["product_name"] == account
        assert item["order"]["order_id"] == number
        assert db.get(Chat, item["chat_id"]).account_id == account
        assert [row["request_number"] for row in item["returns"]] == [f"claim-{number}"]
        assert [row["amount"] for row in item["return_history"]] == [int(number)]
    for review_id in ("unproven", "conflict"):
        item = card(db, review_id)
        assert item["chat_id"] is None and item["order"] is None and not item["returns"] and not item["return_history"]
    assert card(db, "official")["order"]["status"] == "buyout"
    assert card(db, "raw-price")["order"]["order_price"] is None


def test_official_and_f12_complement_fields_and_preserve_original(db, monkeypatch):
    # Field merge scenario uses a fake provider with verified paging capability.
    monkeypatch.setattr("app.wb_case_client.wb_quota_tier", lambda _: "personal")
    seen = utcnow() - timedelta(days=1)
    _apply_reviews(db, "zhelezoglo", {"data": {"feedbacks": [{
        "id": "merge", "valuation": 1, "feedbackInfo": {"feedbackText": "Было", "feedbackTextPros": "Плюс"},
    }]}}, seen)
    db.commit()

    class Client:
        def __init__(self, *_args):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def list_feedback_page(self, *, answered, **_):
            if not answered:
                return []
            return [{"id": "merge", "productValuation": 2, "originalPros": "Плюс WB",
                     "text": "Стало", "cons": "Минус", "photoLinks": [{"fullSize": "https://example.test/1.jpg"}],
                     "answer": {"text": "Ответ", "createdDate": "2026-12-01T10:00:00Z"}}]

    monkeypatch.setattr(case_services, "WBCaseClient", Client)
    settings = Settings(_env_file=None, app_mode="live", feedback_cache_minutes=1)
    asyncio.run(case_services.sync_feedback_cache(db, settings, "zhelezoglo", "test-token"))
    _apply_reviews(db, "zhelezoglo", {"data": {"feedbacks": [{
        "id": "merge", "feedbackInfo": {"video": {"link": "https://example.test/video"}}}
    ]}}, utcnow())
    db.commit()
    item = card(db, "merge")
    assert (item["text"], item["pros"], item["cons"], item["rating"], item["seller_answer"]) == (
        "Стало", "Плюс", "Минус", 2, "Ответ")
    assert item["first_version"]["pros"] == "Плюс WB"
    assert item["first_version"]["text"] is None
    assert item["media"]["photos"][0]["fullSize"].endswith("1.jpg")
    assert item["media"]["video"]["link"].endswith("video")


def test_read_flag_requires_real_boolean_and_fresh_observation():
    seen = datetime(2026, 12, 1, tzinfo=timezone.utc)
    raw = {"id": "x", "wasViewed": False, "productValuation": 2}
    for invalid in ({}, {"wasViewed": None}, {"wasViewed": 1}, {"wasViewed": "true"}):
        raw = json.loads(merge_official_review_raw(raw, {"id": "x", **invalid}))
        assert raw["wasViewed"] is False
    raw = json.loads(merge_internal_review_raw(raw, {"id": "x", "wasViewed": True, "feedbackInfo": {"rid": "R"}},
                                               seen + timedelta(days=1), legacy_observed_at=seen))
    assert raw["wasViewed"] is True
    raw = json.loads(merge_internal_review_raw(raw, {"id": "x", "wasViewed": False}, seen))
    assert raw["wasViewed"] is True
    raw = json.loads(merge_official_review_raw(raw, {"id": "x", "wasViewed": False}))
    assert raw["wasViewed"] is False


def test_review_card_exposes_only_confirmed_read_flag(db):
    states = {"read": True, "unread": False, "missing": None, "invalid": "false"}
    for feedback_id, state in states.items():
        db.add(ReviewSnapshot(account_id="zhelezoglo", feedback_id=feedback_id,
                              raw_json=json.dumps({"wasViewed": state} if state is not None else {})))
    db.commit()
    assert {key: card(db, key)["was_viewed"] for key in states} == {
        "read": True, "unread": False, "missing": None, "invalid": None,
    }


def _linked_review(account, feedback_id, *, parent=None, child=None, text=None, rating=None, nm_id="42", rid=None):
    return ReviewSnapshot(
        account_id=account, feedback_id=feedback_id, nm_id=nm_id, rid=rid, current_text=text, rating=rating,
        raw_json=json.dumps({"id": feedback_id, "parentFeedbackId": parent, "childFeedbackId": child}),
    )


def test_linked_feedback_keeps_cabinets_and_action_ids_separate(db):
    for account in ("zhelezoglo", "darashina"):
        db.add_all([
            _linked_review(account, "original", child="extra", text=f"основной {account}", rating=1),
            _linked_review(account, "extra", parent="original", text=f"дополнение {account}", rating=4),
        ])
    db.commit()
    for account in ("zhelezoglo", "darashina"):
        for selected_id in ("original", "extra"):
            item = card(db, selected_id, account)
            assert item["feedback_id"] == selected_id
            assert (item["first_version"]["kind"], item["first_version"]["source_feedback_id"],
                    item["first_version"]["text"], item["first_version"]["rating"]) == (
                "wb_original", "original", f"основной {account}", 1)
            assert (item["current_version"]["source_feedback_id"], item["current_version"]["text"],
                    item["current_version"]["rating"]) == ("extra", f"дополнение {account}", 4)
            assert item["rating"] == (1 if selected_id == "original" else 4)
        items = workspace_reviews(db=db, account_id=account)["items"]
        assert {item["feedback_id"] for item in items} == {"original", "extra"}


def test_one_sided_wb_reference_is_sufficient_and_does_not_transfer_order_links(db):
    seen = datetime(2026, 12, 3)
    publication = datetime(2026, 11, 1)
    original = _linked_review("zhelezoglo", "a", text="Текст", rid="R")
    original.review_created_at, original.last_seen_at = publication, seen
    supplement = _linked_review("zhelezoglo", "b", parent="a", rating=5)
    supplement.raw_json = merge_official_review_raw(supplement.raw_json, {"id": "b", "productValuation": 5})
    db.add_all([original, supplement, OrderSnapshot(account_id="zhelezoglo", rid="R", order_id="123"),
                ReviewSnapshot(account_id="zhelezoglo", feedback_id="bad-json", raw_json="not-json")])
    db.commit()
    for selected_id in ("a", "b"):
        item = card(db, selected_id)
        assert item["first_version"]["text"] == "Текст"
        assert item["first_version"]["published_at"] == publication.isoformat()
        assert item["first_version"]["observed_at"] == seen.isoformat()
        assert item["current_version"]["source_feedback_id"] == "b"
        if selected_id == "b":
            assert item["rid"] is None and item["order"] is None


@pytest.mark.parametrize("start", ["legacy_then_fetch", "legacy_then_official", "official_then_fetch"])
@pytest.mark.parametrize("key,own,linked", [("parentFeedbackId", "b", "a"), ("childFeedbackId", "a", "b")])
def test_fetch_links_survive_sparse_and_out_of_order_sources(db, start, key, own, linked):
    seen = datetime(2026, 12, 1, tzinfo=timezone.utc)
    legacy = {"id": own, key: linked, "productInfo": {"nmId": "42", "name": "Лампа"}}
    official = {"id": own, "productDetails": {"nmId": 42}}
    if start == "legacy_then_official":
        saved = merge_official_review_raw(legacy, official, legacy_observed_at=seen)
    elif start == "official_then_fetch":
        saved = merge_internal_review_raw(official, legacy, seen)
    else:
        saved = merge_internal_review_raw(legacy, {"id": own, key: linked}, seen, legacy_observed_at=seen)
    saved = merge_internal_review_raw(saved, {"id": own, key: None, "feedbackInfo": {"rid": "R"}},
                                      seen + timedelta(days=2))
    saved = merge_internal_review_raw(saved, {"id": own, key: "stale"}, seen - timedelta(days=1))
    assert f12_projection(saved)[key] == linked
    assert key not in json.loads(saved)  # Seller data retains its own provenance.
    anchor = _linked_review("zhelezoglo", own, text=own)
    anchor.raw_json = saved
    db.add_all([anchor, _linked_review("zhelezoglo", linked, text=linked)])
    db.commit()
    item = card(db, own)
    assert item["product_name"] == "Лампа"
    assert item["first_version"]["source_feedback_id"] == "a"
    assert item["current_version"]["source_feedback_id"] == "b"
    anchor.raw_json = merge_official_review_raw(saved, {**official, key: "other"})
    db.commit()
    assert json.loads(anchor.raw_json)[key] == "other" and f12_projection(anchor.raw_json)[key] == linked
    assert "source_feedback_id" not in card(db, own)["current_version"]


@pytest.mark.parametrize("conflict", ["missing", "foreign", "backlink", "sku", "rid", "cycle", "branch", "empty"])
def test_missing_or_conflicting_link_does_not_replace_selected_versions(db, conflict):
    child = _linked_review("zhelezoglo", "extra", parent="original", text="Здесь", rating=4, rid="order")
    db.add(child)
    if conflict != "missing":
        parent = _linked_review("darashina" if conflict == "foreign" else "zhelezoglo", "original",
                                child="different" if conflict == "backlink" else "extra",
                                parent="extra" if conflict == "cycle" else None,
                                text="" if conflict == "empty" else "Чужой текст",
                                nm_id="other" if conflict == "sku" else "42",
                                rid="different-order" if conflict == "rid" else None)
        db.add(parent)
    if conflict == "branch":
        db.add(_linked_review("zhelezoglo", "another", parent="original", text="Второе дополнение"))
    db.commit()
    item = card(db, "extra")
    assert item["first_version"]["kind"] == "unavailable"
    assert item["current_version"]["text"] == "Здесь"
