from datetime import datetime, timedelta, timezone

import pytest

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.database import Base
from app.config import Settings
from app.communication_quota import BASIC_INTERVAL, reserve_list_turn
from app.models import Account, SyncState
from app.internal_adapters import _apply_questions
from app import question_repository
from app.question_repository import QuestionSnapshot, question_fields, question_items, sync_question_cache
from app.workspace_modules import workspace_questions


def run_immediate(coroutine):
    """The mocked fetch completes without IO, so an event loop is unnecessary."""
    try:
        coroutine.send(None)
    except StopIteration as finished:
        return finished.value
    raise AssertionError("Unexpected asynchronous IO in repository unit test")


def question_source(monkeypatch, rows):
    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def list_question_page(self, *, answered, **_):
            return [item for item, status in rows if status is answered]

    monkeypatch.setattr(question_repository, "WBCaseClient", lambda *_: Client())


@pytest.fixture
def poll_questions(monkeypatch):
    stamp = datetime(2025, 1, 29, 9, tzinfo=timezone.utc)
    monkeypatch.setattr(question_repository, "utcnow", lambda: stamp)
    token = "synthetic-unknown"
    first_poll = True

    def poll(db, settings):
        nonlocal stamp, first_poll
        if not first_poll:
            # The other list takes the next turn in the shared questions/feedbacks budget.
            stamp += BASIC_INTERVAL
            assert reserve_list_turn(db, "zhelezoglo", "feedbacks", token, now=stamp)
            stamp += BASIC_INTERVAL
        first_poll = False
        return run_immediate(sync_question_cache(db, settings, "zhelezoglo", token, force=True))

    return poll


def question_payload(answer=None):
    return {
        "id": "question-1",
        "text": "Как собрать лампу?",
        "createdDate": "2025-01-27T11:38:21.202143857Z",
        "state": "wbRu",
        "answer": answer,
        "productDetails": {"nmId": 224747484, "productName": "Лампа", "supplierArticle": "L-1"},
        "wasViewed": False,
        "isWarned": False,
    }


def test_official_question_shape_and_validation():
    raw = question_payload({"text": "См. инструкцию", "createDate": "2025-01-28T08:24:37Z"})
    fields = question_fields(raw, True)
    assert fields["question_id"] == "question-1"
    assert fields["nm_id"] == "224747484"
    assert fields["answer_text"] == "См. инструкцию"
    assert fields["question_created_at"].year == 2025
    assert question_items({"data": {"questions": [raw]}, "error": False}) == [raw]


def test_questions_upsert_and_account_isolation(monkeypatch, poll_questions):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([
            Account(id="zhelezoglo", name="Тестовый", token_env="A"),
            Account(id="darashina", name="Демо", token_env="B"),
            Account(id="pobeda", name="Учебный", token_env="C"),
        ])
        db.commit()
        settings = Settings(_env_file=None, feedback_cache_minutes=60)
        question_source(monkeypatch, [(question_payload(), False)])
        assert run_immediate(sync_question_cache(db, settings, "pobeda", "dummy", force=True))["skipped"] is True
        assert poll_questions(db, settings) == {"questions": 1, "changed": True, "partial": True}
        assert poll_questions(db, settings) == {"questions": 0, "changed": False, "partial": False}
        source = db.scalar(select(SyncState).where(SyncState.account_id == "zhelezoglo", SyncState.source == "questions"))
        assert source.status == "success"
        z = workspace_questions(db=db, account_id="zhelezoglo", answered=None, q="")
        assert [item["text"] for item in z["items"]] == ["Как собрать лампу?"]
        assert workspace_questions(db=db, account_id="darashina", answered=None, q="")["items"] == []

        item = question_payload({"text": "См. инструкцию", "createDate": "2025-01-28T08:24:37Z"})
        item.pop("wasViewed")
        question_source(monkeypatch, [(item, True)])
        assert poll_questions(db, settings) == {"questions": 0, "changed": False, "partial": True}
        assert poll_questions(db, settings) == {"questions": 1, "changed": True, "partial": False}
        saved = db.scalars(select(QuestionSnapshot)).all()
        assert len(saved) == 1
        assert saved[0].is_answered is True
        assert saved[0].was_viewed is False
        assert saved[0].answer_text == "См. инструкцию"
        assert poll_questions(db, settings) == {"questions": 0, "changed": False, "partial": True}
        replay = poll_questions(db, settings)
        assert replay == {"questions": 1, "changed": False, "partial": False}
        assert workspace_questions(db=db, account_id="all", answered=False, q="")["items"] == []


def test_sparse_and_replayed_questions_preserve_wb_answer_and_product(monkeypatch, poll_questions):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, autoflush=False) as db:
        db.add(Account(id="zhelezoglo", name="Кабинет", token_env="TEST"))
        db.commit()
        complete = question_payload({"text": "Ответ", "createDate": "2025-01-28T08:24:37Z"})
        complete.update(state="none", isWarned=True)
        incoming = [(complete, True), ({"id": "question-1"}, False)]

        question_source(monkeypatch, incoming)
        sync = Settings(_env_file=None, feedback_cache_minutes=1)
        assert poll_questions(db, sync) == {"questions": 1, "changed": True, "partial": True}
        assert poll_questions(db, sync) == {"questions": 1, "changed": True, "partial": False}
        row = db.scalar(select(QuestionSnapshot))
        observed = row.last_seen_at
        older = {"id": "question-1", "wasViewed": True, "answer": {"answerText": "Старый ответ"},
                 "questionInfo": {"status": "new"}, "productInfo": {"name": "Старое название"}}
        _apply_questions(db, "zhelezoglo", {"data": {"questions": [older]}}, observed - timedelta(days=1))
        recent = {"id": "question-1", "questionInfo": {"status": "declined"}}
        _apply_questions(db, "zhelezoglo", {"data": {"questions": [recent]}}, observed + timedelta(minutes=1))
        db.commit()
        assert (row.state, row.answer_text, row.is_answered, row.was_viewed, row.is_warned) == (
            "none", "Ответ", True, False, True)
        assert (row.text, row.nm_id, row.supplier_article, row.product_name) == (
            "Как собрать лампу?", "224747484", "L-1", "Лампа")
        assert row.answer_created_at.day == 28 and row.question_created_at.day == 27
    engine.dispose()
