import asyncio
from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app import case_services
from app.config import get_settings
from app.database import Base
from app.internal_adapters import _apply_reviews
from app.models import Account, ReviewSnapshot, SyncState, utcnow
from app.review_answer_evidence import LIST_FILTER_KEY, review_answer_state
from app.wb_case_client import WBCaseClient


def test_legacy_official_null_and_missing_seller_evidence_are_distinct():
    empty = SimpleNamespace(seller_answer_text=None)
    official = {"_official_source": "wb_feedback_api"}
    assert review_answer_state(empty, {**official, "answer": None}) == "unanswered"
    assert review_answer_state(empty, official) == "unknown"
    for raw in ({"feedbackInfo": {"wasViewed": True}}, {"productInfo": {}, "answer": None}, {"answer": {}}):
        assert review_answer_state(empty, raw) == "unknown"
    assert review_answer_state(empty, {"isAnswered": False, "feedbackInfo": {}}) == "unanswered"
    assert review_answer_state(empty, {"answer": {"answerText": "Ответ"}}) == "answered"
    assert review_answer_state(SimpleNamespace(seller_answer_text="Прежний текст"), {**official, "answer": None}) == "unknown"
    assert review_answer_state(empty, {**official, "answer": {"text": "Ответ"}, "isAnswered": False}) == "unknown"
    assert review_answer_state(empty, {"_official_source": "wb_feedback_api", "answer": {"text": "  "}}) == "unknown"


def test_processed_list_with_full_empty_answer_and_content_is_not_a_reply():
    from app.review_answer_evidence import EVIDENCE_KEY, official_answer_observation
    row = SimpleNamespace(feedback_id="demo", nm_id=12, seller_answer_text=None)
    raw = {"_official_source": "wb_feedback_api", "id": "demo", "productDetails": {"nmId": 12},
           "productValuation": 4, "answer": None, "text": "", "pros": "", "cons": "",
           "photoLinks": None, "video": None, "bables": [], LIST_FILTER_KEY: True,
           EVIDENCE_KEY: {"source": "official", "state": "unknown"}}
    assert official_answer_observation(raw) == review_answer_state(row, raw) == "rating_only"
    for content in ({"pros": "Удобно"}, {"cons": "Маленький"}, {"bables": ["Цвет"]}):
        full = {**raw, **content}
        assert official_answer_observation(full) == review_answer_state(row, full) == "unanswered"
        for key in ("answer", "video", "text"):
            partial = {k: v for k, v in full.items() if k != key}
            assert official_answer_observation(partial) == review_answer_state(row, partial) == "unknown"
        for conflict in ({"id": "other"}, {"productDetails": {"nmId": 19}}, {"isAnswered": True},
                         {"_official_source": "other"}, {"video": "broken"},
                         {EVIDENCE_KEY: {"source": "seller_internal_fetch", "state": "unknown"}}):
            assert review_answer_state(row, {**full, **conflict}) == "unknown"
        row.seller_answer_text = "История"
        assert review_answer_state(row, full) == "unknown"
        row.seller_answer_text = None


def test_list_membership_survives_partial_responses_and_answer_edits_trigger_change(monkeypatch):
    # Field merge scenario uses a fake provider with verified paging capability.
    monkeypatch.setattr("app.wb_case_client.wb_quota_tier", lambda _: "personal")
    seen_requests = []
    client = WBCaseClient("test", "https://example.invalid", "https://example.invalid", "https://example.invalid")

    async def request(_method, _url, _name, *, params, retry):
        assert retry is False
        seen_requests.append(params["isAnswered"])
        return {"data": {"feedbacks": [{"id": params["isAnswered"]}]}}

    monkeypatch.setattr(client, "_request", request)
    listed = asyncio.run(client.list_feedbacks(max_items=2))
    assert seen_requests == ["false", "true"]
    assert [(r["id"], r[LIST_FILTER_KEY]) for r in listed] == [("false", False), ("true", True)]
    class Fake:
        rows = listed

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def list_feedback_page(self, *, answered, **_):
            return [row for row in self.rows if row.get(LIST_FILTER_KEY, bool(row.get("answer"))) is answered]

    storage = create_engine("sqlite://")
    Base.metadata.create_all(storage)
    monkeypatch.setattr(case_services, "WBCaseClient", lambda *_args: fake)
    fake = Fake()
    try:
        with Session(storage) as db:
            db.add(Account(id="zhelezoglo", name="Test", token_env="TEST"))
            db.commit()
            def sync(rows):
                fake.rows = rows
                state = db.scalar(select(SyncState).where(SyncState.source == "feedbacks"))
                if state:
                    state.last_sync_at = None
                    db.commit()
                return asyncio.run(case_services.sync_feedback_cache(db, get_settings(), "zhelezoglo", "test"))

            def state(number):
                row = db.scalar(select(ReviewSnapshot).where(ReviewSnapshot.feedback_id == number))
                return review_answer_state(row, row.raw_json)

            assert sync(listed)["changed"] and (state("false"), state("true")) == ("unanswered", "unknown")
            assert sync([{"id": "false"}])["changed"] is False
            assert state("false") == "unanswered"
            first = {"id": "false", "answer": {"text": "Старый ответ"}}
            revised = {"id": "false", "answer": {"text": "Новая редакция"}}
            assert sync([first])["changed"] and state("false") == "answered"
            assert sync([revised])["changed"]
            assert not sync([revised])["changed"]
            assert db.scalar(select(ReviewSnapshot.seller_answer_text).where(ReviewSnapshot.feedback_id == "false")) == "Новая редакция"
            now = utcnow()
            stale = {"data": {"feedbacks": [{"id": "false", "isAnswered": False}]}}
            _apply_reviews(db, "zhelezoglo", stale, now - timedelta(days=1))
            assert state("false") == "answered"
            assert sync([{"id": "false", "answer": None, LIST_FILTER_KEY: False}])["changed"]
            assert state("false") == "unanswered"
            _apply_reviews(db, "zhelezoglo", {"data": {"feedbacks": [{"id": "false", "feedbackInfo": {}}]}}, now + timedelta(hours=1))
            assert state("false") == "unanswered"
            _apply_reviews(db, "zhelezoglo", {"data": {"feedbacks": [{"id": "false", "answer": {"answerText": "Новый"}}]}},
                           now + timedelta(hours=2))
            assert state("false") == "answered"
    finally:
        storage.dispose()
