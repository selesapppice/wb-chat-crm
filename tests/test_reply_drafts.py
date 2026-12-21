"""Local-only reply drafts and fake WB responses; no live WB requests."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import httpx
import base64
import json
import time
from types import SimpleNamespace
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

from app.config import Settings
from app.database import Base
from app.models import Account, InternalWbAccountBinding, ReplyActionLog, ReplyDraft, ReviewSnapshot
from app.question_repository import QuestionSnapshot
from app.wb_case_client import WBCaseClient
from app.wb_client import WBAPIError
from app.workspace_modules import (
    ReplyDraftBody, SendReplyBody, delete_reply_draft, get_reply_draft, save_reply_draft,
    send_official_reply,
    workspace_questions, workspace_reviews,
)
from app import workspace_modules


def local_request(origin=None):
    headers = [(b"host", b"testserver")]
    if origin:
        headers.append((b"origin", origin.encode()))
    return Request({"type": "http", "method": "PUT", "path": "/api/workspace/drafts",
                    "scheme": "http", "server": ("testserver", 80), "client": ("testclient", 1234),
                    "headers": headers})


def user_request(user_id):
    request = local_request()
    request.state.auth_user = SimpleNamespace(id=user_id, role="employee")
    return request


def run_immediate(coroutine):
    try:
        coroutine.send(None)
    except StopIteration as finished:
        return finished.value
    raise AssertionError("Unexpected asynchronous IO in fake-response unit test")


def test_drafts_persist_for_exact_account_and_verified_source_only():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([
            Account(id="zhelezoglo", name="Железогло", token_env="A"),
            Account(id="darashina", name="Дарашина", token_env="B"),
        ])
        db.flush()
        db.add_all([
            ReviewSnapshot(account_id="zhelezoglo", feedback_id="same-id", rating=3),
            ReviewSnapshot(account_id="darashina", feedback_id="same-id", rating=5),
            QuestionSnapshot(account_id="zhelezoglo", question_id="question-1", text="Вопрос"),
        ])
        db.commit()
        request = local_request()
        result = save_reply_draft("review", "zhelezoglo", "same-id", ReplyDraftBody(text=" Ответ Железогло "), request, db)
        assert result["sent_to_wb"] is False
        assert result["text"] == "Ответ Железогло"
        save_reply_draft("review", "darashina", "same-id", ReplyDraftBody(text="Ответ Дарашиной"), request, db)
        save_reply_draft("question", "zhelezoglo", "question-1", ReplyDraftBody(text="Ответ на вопрос"), request, db)
        assert get_reply_draft("review", "zhelezoglo", "same-id", db)["text"] == "Ответ Железогло"
        assert get_reply_draft("review", "darashina", "same-id", db)["text"] == "Ответ Дарашиной"
        assert workspace_questions(db=db, account_id="zhelezoglo", answered=None, q="")["items"][0]["draft_text"] == "Ответ на вопрос"
        assert workspace_reviews(db=db, account_id="darashina", rating=None, q="")["items"][0]["draft_text"] == "Ответ Дарашиной"
        assert len(db.scalars(select(ReplyDraft)).all()) == 3
        with pytest.raises(HTTPException) as missing:
            save_reply_draft("question", "darashina", "question-1", ReplyDraftBody(text="Чужой"), request, db)
        assert missing.value.status_code == 404
        with pytest.raises(HTTPException) as excluded:
            save_reply_draft("review", "pobeda", "same-id", ReplyDraftBody(text="Чужой"), request, db)
        assert excluded.value.status_code == 404
        assert delete_reply_draft("review", "zhelezoglo", "same-id", request, db, result["revision"])["sent_to_wb"] is False
        assert get_reply_draft("review", "zhelezoglo", "same-id", db)["text"] == ""
        assert get_reply_draft("review", "darashina", "same-id", db)["text"] == "Ответ Дарашиной"
    with Session(engine) as db:
        assert get_reply_draft("review", "darashina", "same-id", db)["text"] == "Ответ Дарашиной"


@pytest.mark.parametrize("kind", ["review", "question"])
def test_stale_draft_versions_cannot_replace_or_recreate_employee_text(tmp_path, kind):
    engine = create_engine(f"sqlite:///{tmp_path / 'drafts.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id="zhelezoglo", name="Кабинет", token_env="TEST"))
        db.add(ReviewSnapshot(account_id="zhelezoglo", feedback_id="record"))
        db.add(QuestionSnapshot(account_id="zhelezoglo", question_id="record"))
        db.commit()
    request = user_request(1)
    args = (kind, "zhelezoglo", "record")
    with Session(engine) as first, Session(engine) as second:
        def save(db, text, base):
            return save_reply_draft(*args, ReplyDraftBody(text=text, base_revision=base), request, db)

        base = get_reply_draft(*args, second, request)["revision"]
        added = save(first, "Первая запись", base)
        with pytest.raises(HTTPException) as stale_add:
            save(second, "Старая вкладка", base)
        assert stale_add.value.status_code == 409
        assert stale_add.value.detail["revision"] == added["revision"]
        edited = save(first, "Продолжение", added["revision"])
        assert save(first, edited["text"], edited["revision"])["revision"] == edited["revision"]
        with pytest.raises(HTTPException) as stale_delete:
            delete_reply_draft(*args, request, second, added["revision"])
        assert stale_delete.value.detail["text"] == "Продолжение"
        deleted = delete_reply_draft(*args, request, first, edited["revision"])
        assert deleted["text"] == "" and deleted["revision"] != base
        for stale in (base, added["revision"], edited["revision"]):
            with pytest.raises(HTTPException) as conflict:
                save(second, "Опоздавшая запись", stale)
            assert conflict.value.status_code == 409 and conflict.value.detail["revision"] == deleted["revision"]
        assert save(second, "Новый текст", deleted["revision"])["sent_to_wb"] is False
    engine.dispose()


def test_simultaneous_draft_creates_and_updates_have_one_winner(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'race.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id="zhelezoglo", name="Кабинет", token_env="TEST"))
        db.add(ReviewSnapshot(account_id="zhelezoglo", feedback_id="record"))
        db.commit()
    args = ("review", "zhelezoglo", "record")
    for edit in ("create", "update"):
        with Session(engine) as db:
            base = get_reply_draft(*args, db)["revision"]
        barrier = Barrier(2)

        def write(number):
            with Session(engine) as db:
                body = ReplyDraftBody(text=f"{edit} {number}", base_revision=base)
                barrier.wait(timeout=5)
                try:
                    return 200, save_reply_draft(*args, body, local_request(), db)["text"]
                except HTTPException as error:
                    return error.status_code, error.detail["text"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = sorted(pool.map(write, (1, 2)))
        assert [code for code, _ in outcomes] == [200, 409]
        assert outcomes[0][1] == outcomes[1][1]
    engine.dispose()


def test_local_draft_write_rejects_foreign_origin():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        with pytest.raises(HTTPException) as error:
            save_reply_draft("review", "zhelezoglo", "id", ReplyDraftBody(text="Текст"),
                             local_request("http://evil.example"), db)
        assert error.value.status_code == 403


def test_drafts_do_not_cross_employee_sessions():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id="zhelezoglo", name="Железогло", token_env="A"))
        db.add(ReviewSnapshot(account_id="zhelezoglo", feedback_id="review-1"))
        db.commit()
        first, second = user_request(11), user_request(12)
        first_base = get_reply_draft("review", "zhelezoglo", "review-1", db, first)["revision"]
        second_base = get_reply_draft("review", "zhelezoglo", "review-1", db, second)["revision"]
        assert first_base != second_base
        with pytest.raises(HTTPException) as changed_owner:
            save_reply_draft("review", "zhelezoglo", "review-1",
                             ReplyDraftBody(text="Старое окно", base_revision=first_base), second, db)
        assert changed_owner.value.status_code == 409
        save_reply_draft("review", "zhelezoglo", "review-1", ReplyDraftBody(text="Первый"), first, db)
        assert get_reply_draft("review", "zhelezoglo", "review-1", db, first)["text"] == "Первый"
        assert get_reply_draft("review", "zhelezoglo", "review-1", db, second)["text"] == ""
        assert workspace_reviews(db=db, account_id="zhelezoglo", rating=None, q="", request=second)["items"][0]["draft_text"] == ""
        save_reply_draft("review", "zhelezoglo", "review-1", ReplyDraftBody(text="Второй"), second, db)
        assert workspace_reviews(db=db, account_id="zhelezoglo", rating=None, q="", request=first)["items"][0]["draft_text"] == "Первый"
        assert workspace_reviews(db=db, account_id="zhelezoglo", rating=None, q="", request=second)["items"][0]["draft_text"] == "Второй"
        assert get_reply_draft("review", "zhelezoglo", "review-1", db)["text"] == ""


def test_draft_http_route_updates_local_card_only():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id="zhelezoglo", name="Железогло", token_env="A"))
        db.add(ReviewSnapshot(account_id="zhelezoglo", feedback_id="review-1"))
        db.commit()
        api = FastAPI()
        api.include_router(workspace_modules.router)
        api.dependency_overrides[workspace_modules.get_workspace_db] = lambda: db
        client = TestClient(api)
        path = "/api/workspace/drafts/review/zhelezoglo/review-1"
        saved = client.put(path, json={"text": "Локальный ответ"})
        assert saved.status_code == 200 and saved.json()["sent_to_wb"] is False
        assert client.get(path).json()["text"] == "Локальный ответ"
        assert client.get("/api/workspace/reviews?account_id=zhelezoglo").json()["items"][0]["draft_text"] == "Локальный ответ"


class FakeHttpClient:
    def __init__(self, status_code=200):
        self.calls = []
        self.status_code = status_code

    async def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return httpx.Response(self.status_code, json={"data": None, "error": False},
                              request=httpx.Request(method, url))


def case_client(fake):
    client = WBCaseClient("fake-token", "https://feedbacks-api.wildberries.ru",
                          "https://marketplace-api.wildberries.ru")
    client._client = fake
    return client


def test_official_reply_methods_use_exact_payload_and_one_attempt():
    assert Settings.model_fields["allow_review_answers"].default is False
    assert Settings.model_fields["allow_question_answers"].default is False
    fake = FakeHttpClient()
    client = case_client(fake)
    run_immediate(client.answer_feedback("review-id", " Спасибо "))
    assert fake.calls == [("POST", "https://feedbacks-api.wildberries.ru/api/v1/feedbacks/answer",
                           {"json": {"id": "review-id", "text": "Спасибо"}})]

    fake = FakeHttpClient()
    client = case_client(fake)
    run_immediate(client.answer_question("question-id", " Ответ ", public=True))
    assert fake.calls[0] == ("PATCH", "https://feedbacks-api.wildberries.ru/api/v1/questions",
                             {"json": {"id": "question-id", "answer": {"text": "Ответ"}, "state": "wbRu"}})
    assert len(fake.calls) == 1
    fake = FakeHttpClient()
    client = case_client(fake)
    run_immediate(client.answer_question("question-id", "Ответ", public=False))
    assert fake.calls[0] == ("PATCH", "https://feedbacks-api.wildberries.ru/api/v1/questions",
                             {"json": {"id": "question-id", "answer": {"text": "Ответ"}, "state": "none"}})
    assert len(fake.calls) == 1

    fake = FakeHttpClient(status_code=503)
    client = case_client(fake)
    with pytest.raises(WBAPIError):
        run_immediate(client.answer_feedback("review-id", "Спасибо"))
    assert len(fake.calls) == 1


SELLER_ID = "55555555-5555-4555-8555-555555555555"


def fake_token(mask):
    payload = {"sid": SELLER_ID, "exp": int(time.time()) + 3600, "s": mask, "acc": 3, "t": False}
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"header.{encoded}.signature"


class FakeWB:
    calls = []
    answer_error = False
    returned_state = None

    def __init__(self, *_args, **_kwargs):
        self.review_answer = None
        self.question_answer = None
        self.question_state = "suppliersPortalSynch"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        pass

    async def get_feedback(self, source_id):
        self.calls.append(("get_feedback", source_id))
        return {"data": {"id": source_id, "answer": {"text": self.review_answer} if self.review_answer else None}, "error": False}

    async def get_question(self, source_id):
        self.calls.append(("get_question", source_id))
        return {"data": {"id": source_id, "answer": {"text": self.question_answer} if self.question_answer else None,
                         "state": self.returned_state or self.question_state}, "error": False}

    async def answer_feedback(self, source_id, text):
        self.calls.append(("answer_feedback", source_id, text))
        if self.answer_error:
            raise RuntimeError("timeout")
        self.review_answer = text
        return {"data": None, "error": False}

    async def answer_question(self, source_id, text, *, public):
        self.calls.append(("answer_question", source_id, text, public))
        if self.answer_error:
            raise RuntimeError("timeout")
        self.question_answer = text
        self.question_state = "wbRu" if public else "none"
        return {"data": None, "error": False}


def reply_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = Session(engine)
    db.add(Account(id="zhelezoglo", name="Железогло", token_env="A"))
    db.flush()
    db.add(InternalWbAccountBinding(account_id="zhelezoglo", supplier_id=SELLER_ID))
    db.add(ReviewSnapshot(account_id="zhelezoglo", feedback_id="review-1"))
    db.add(QuestionSnapshot(account_id="zhelezoglo", question_id="question-1", text="Вопрос"))
    db.commit()
    return db


def enable_fake_reply(monkeypatch, token, *, review=True, question=True, wb_type=FakeWB):
    settings = SimpleNamespace(demo_mode=False, allow_review_answers=review, allow_question_answers=question,
                               wb_feedbacks_api_base_url="https://feedbacks-api.wildberries.ru",
                               wb_marketplace_api_base_url="https://marketplace-api.wildberries.ru")
    monkeypatch.setattr(workspace_modules, "get_settings", lambda: settings)
    monkeypatch.setattr(workspace_modules, "account_token", lambda _settings, _account: token)
    monkeypatch.setattr(workspace_modules, "WBCaseClient", wb_type)


def test_manual_official_reply_requires_write_rights_and_exact_confirmation(monkeypatch):
    db = reply_session()
    with db:
        FakeWB.calls = []
        enable_fake_reply(monkeypatch, fake_token(1 << 7), review=False)
        with pytest.raises(HTTPException) as off:
            run_immediate(send_official_reply("review", "zhelezoglo", "review-1",
                                              SendReplyBody(text="Спасибо", confirmation="review-1"), user_request(1), db))
        assert off.value.status_code == 403 and FakeWB.calls == []
        enable_fake_reply(monkeypatch, fake_token((1 << 7) | (1 << 30)))
        with pytest.raises(HTTPException) as read_only:
            run_immediate(send_official_reply("review", "zhelezoglo", "review-1",
                                              SendReplyBody(text="Спасибо", confirmation="review-1"), user_request(1), db))
        assert read_only.value.status_code == 403 and FakeWB.calls == []
        enable_fake_reply(monkeypatch, fake_token(1 << 2))
        with pytest.raises(HTTPException) as wrong_category:
            run_immediate(send_official_reply("review", "zhelezoglo", "review-1",
                                              SendReplyBody(text="Спасибо", confirmation="review-1"), user_request(1), db))
        assert wrong_category.value.status_code == 403 and FakeWB.calls == []
        enable_fake_reply(monkeypatch, fake_token(1 << 7))
        with pytest.raises(HTTPException) as wrong:
            run_immediate(send_official_reply("review", "zhelezoglo", "review-1",
                                              SendReplyBody(text="Спасибо", confirmation="wrong"), user_request(1), db))
        assert wrong.value.status_code == 409 and FakeWB.calls == []


def test_manual_official_reply_is_one_shot_verified_and_deduplicated(monkeypatch):
    db = reply_session()
    with db:
        FakeWB.calls = []
        FakeWB.answer_error = False
        enable_fake_reply(monkeypatch, fake_token(1 << 7))
        result = run_immediate(send_official_reply("question", "zhelezoglo", "question-1",
                                                   SendReplyBody(text="Публичный ответ", confirmation="question-1"),
                                                   user_request(1), db))
        assert result["status"] == "verified"
        assert FakeWB.calls == [("get_question", "question-1"),
                                ("answer_question", "question-1", "Публичный ответ", True),
                                ("get_question", "question-1")]
        with pytest.raises(HTTPException) as duplicate:
            run_immediate(send_official_reply("question", "zhelezoglo", "question-1",
                                              SendReplyBody(text="Другой ответ", confirmation="question-1"),
                                              user_request(2), db))
        assert duplicate.value.status_code == 409 and len(FakeWB.calls) == 3
        assert db.scalar(select(ReplyActionLog.status)) == "verified"


@pytest.mark.parametrize("returned_state,expected", [(None, "verified"), ("wbRu", "accepted_unverified")])
def test_author_answer_checks_scope_state_and_deduplicates_both_audiences(monkeypatch, returned_state, expected):
    with reply_session() as db:
        monkeypatch.setattr(FakeWB, "calls", [])
        monkeypatch.setattr(FakeWB, "returned_state", returned_state)
        enable_fake_reply(monkeypatch, fake_token(1 << 7))
        body = SendReplyBody(text="Только покупателю", confirmation="question-1", audience="author")
        for kind, requested in (("question", body), ("review", body.model_copy(update={
            "confirmation": "review-1", "acknowledge_decline": True,
        }))):
            with pytest.raises(HTTPException) as invalid:
                run_immediate(send_official_reply(kind, "zhelezoglo", requested.confirmation, requested, user_request(1), db))
            assert invalid.value.status_code == 422 and FakeWB.calls == []
        result = run_immediate(send_official_reply("question", "zhelezoglo", body.confirmation,
                                                   body.model_copy(update={"acknowledge_decline": True}), user_request(1), db))
        assert result["status"] == expected and result["audience"] == "author"
        assert result["verified"] is (expected == "verified")
        assert FakeWB.calls == [("get_question", "question-1"), ("answer_question", "question-1", body.text, False),
                                ("get_question", "question-1")]
        audit = db.scalar(select(ReplyActionLog))
        assert (audit.audience, audit.status) == ("author", expected)
        with pytest.raises(HTTPException) as duplicate:
            run_immediate(send_official_reply("question", "zhelezoglo", body.confirmation,
                                              body.model_copy(update={"audience": "public"}), user_request(1), db))
        assert duplicate.value.status_code == 409 and len(FakeWB.calls) == 3


def test_uncertain_author_write_blocks_public_retry(monkeypatch):
    with reply_session() as db:
        monkeypatch.setattr(FakeWB, "calls", [])
        monkeypatch.setattr(FakeWB, "answer_error", True)
        enable_fake_reply(monkeypatch, fake_token(1 << 7))
        body = SendReplyBody(text="Ответ", confirmation="question-1", audience="author", acknowledge_decline=True)
        with pytest.raises(HTTPException) as uncertain:
            run_immediate(send_official_reply("question", "zhelezoglo", "question-1", body, user_request(1), db))
        assert uncertain.value.status_code == 502
        audit = db.scalar(select(ReplyActionLog))
        assert (audit.audience, audit.status) == ("author", "indeterminate")
        with pytest.raises(HTTPException) as duplicate:
            run_immediate(send_official_reply("question", "zhelezoglo", "question-1",
                                              body.model_copy(update={"audience": "public"}), user_request(2), db))
        assert duplicate.value.status_code == 409 and len(FakeWB.calls) == 2


def test_review_reply_success_uses_verified_id_and_single_post(monkeypatch):
    db = reply_session()
    with db:
        FakeWB.calls = []
        FakeWB.answer_error = False
        enable_fake_reply(monkeypatch, fake_token(1 << 7))
        result = run_immediate(send_official_reply("review", "zhelezoglo", "review-1",
                                                   SendReplyBody(text="Спасибо за отзыв", confirmation="review-1"),
                                                   user_request(1), db))
        assert result["status"] == "verified"
        assert FakeWB.calls == [("get_feedback", "review-1"),
                                ("answer_feedback", "review-1", "Спасибо за отзыв"),
                                ("get_feedback", "review-1")]
        assert workspace_reviews(db=db, account_id="zhelezoglo", rating=None, q="", request=user_request(1))["items"][0]["reply_action_status"] == "verified"


def test_timeout_records_indeterminate_and_never_resends(monkeypatch):
    db = reply_session()
    with db:
        FakeWB.calls = []
        FakeWB.answer_error = True
        enable_fake_reply(monkeypatch, fake_token(1 << 7))
        with pytest.raises(HTTPException) as uncertain:
            run_immediate(send_official_reply("review", "zhelezoglo", "review-1",
                                              SendReplyBody(text="Спасибо", confirmation="review-1"), user_request(1), db))
        assert uncertain.value.status_code == 502
        assert db.scalar(select(ReplyActionLog.status)) == "indeterminate"
        assert FakeWB.calls == [("get_feedback", "review-1"), ("answer_feedback", "review-1", "Спасибо")]
        with pytest.raises(HTTPException) as blocked:
            run_immediate(send_official_reply("review", "zhelezoglo", "review-1",
                                              SendReplyBody(text="Спасибо", confirmation="review-1"), user_request(1), db))
        assert blocked.value.status_code == 409 and len(FakeWB.calls) == 2
    FakeWB.answer_error = False
