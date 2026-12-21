"""Exercise both normal importers through the WB client using synthetic pages and local SQLite."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app import case_services, question_repository
from app.config import Settings
from app.database import Base
from app.feedback_paging import paging_progress
from app.models import Account, ReviewSnapshot, ReviewVersion, SyncState, utcnow
from app.question_repository import QuestionSnapshot
from app.wb_case_client import WBCaseClient, WBCaseHTTPError


CAB = "zhelezoglo"
OTHER = "darashina"
WORKERS = {"feedbacks": case_services.sync_feedback_cache, "questions": question_repository.sync_question_cache}


@pytest.fixture
def local_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'communication.sqlite3'}")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([Account(id=key, name=key, token_env="TEST") for key in (CAB, OTHER)])
        db.commit()
    yield engine
    engine.dispose()


def state(db, source, account=CAB):
    return db.scalar(select(SyncState).where(SyncState.account_id == account, SyncState.source == source))


def model(source):
    return ReviewSnapshot if source == "feedbacks" else QuestionSnapshot


def read(engine, source, account=CAB, token="test"):
    with Session(engine) as db:
        settings = Settings(_env_file=None, feedback_cache_minutes=1)
        return asyncio.run(WORKERS[source](db, settings, account, token))


@pytest.mark.parametrize(("source", "size"), [("feedbacks", 1502), ("questions", 3002)])
def test_resume_through_old_cap_after_restart_and_failed_page(local_db, source, size, monkeypatch):
    # Synthetic provider with independently verified paging capability; not JWT inference.
    monkeypatch.setattr("app.wb_case_client.wb_quota_tier", lambda _: "personal")
    end = datetime(2026, 11, 12, 9, tzinfo=timezone.utc)
    rows = [{"id": f"wb-{n}", "createdDate": (end - timedelta(minutes=n)).isoformat(),
             "text": f"Текст {n}", "productValuation": 4} for n in range(size)]
    # WB moved this ID between the two states during collection; both payloads still matter.
    answered = [{**rows[0], "answer": {"text": "Сохранённый ответ"}}]
    attempts = []
    failed = []
    returned_ids = set()
    old_success = datetime(2026, 10, 1)
    with Session(local_db) as db:
        db.add(SyncState(account_id=CAB, source=source, status="success", last_success_at=old_success))
        db.commit()

    async def transport(_client, method, url, label, *, retry, params):
        assert method == "GET" and url.endswith("/api/v1/" + source) and retry is False
        assert params["order"] == "dateDesc" and 0 < params["take"] <= 100
        attempts.append(dict(params))
        if "dateTo" in params and not failed and len(attempts) >= 5:
            failed.append(dict(params))
            raise WBCaseHTTPError(503, "HTTP 503: test-private-payload")
        data = answered if params["isAnswered"] == "true" else rows
        selected = [r for r in data if params.get("dateFrom", 0) <= datetime.fromisoformat(r["createdDate"]).timestamp()
                    <= params.get("dateTo", end.timestamp())]
        start, take = params["skip"], params["take"]
        page = selected[start:start+take]
        returned_ids.update(r["id"] for r in page)
        return {"error": False, "data": {source: page}}

    monkeypatch.setattr(WBCaseClient, "_request", transport)
    partial_seen = failure_seen = False
    for _ in range(60):
        # A fresh session for every scheduler tick; only the persisted checkpoint survives.
        returned_ids.clear()
        result = read(local_db, source)
        with Session(local_db) as db:
            progress = state(db, source)
            assert result[source] == progress.last_result_count == len(returned_ids)
            count = db.scalar(select(func.count()).select_from(model(source)))
            if progress.status == "success":
                assert not result.get("partial") and not paging_progress(progress.cursor)["history_pending"]
                assert count == size and progress.last_success_at > old_success
                break
            assert result["partial"] and progress.last_success_at == old_success and 0 < count < size
            assert paging_progress(progress.cursor)["history_pending"]
            partial_seen = True
            if progress.status == "error":
                assert "503" in progress.last_error and "test-private" not in progress.last_error
                failure_seen = True
            progress.last_sync_at = utcnow() - timedelta(hours=4)
            db.commit()
    else:
        pytest.fail("The persistent walk never reached the end of both WB lists")
    assert partial_seen and failure_seen and failed
    assert sum(params == failed[0] for params in attempts) >= 2
    with Session(local_db) as db:
        if source == "feedbacks":
            assert db.scalar(select(func.count()).select_from(ReviewVersion)) == size
            saved = db.scalar(select(ReviewSnapshot).where(ReviewSnapshot.feedback_id == "wb-0"))
            assert saved.seller_answer_text == "Сохранённый ответ"
        else:
            saved = db.scalar(select(QuestionSnapshot).where(QuestionSnapshot.question_id == "wb-0"))
            assert saved.answer_text == "Сохранённый ответ" and saved.is_answered
        assert db.scalar(select(func.count()).select_from(model(source)).where(model(source).account_id == OTHER)) == 0


@pytest.mark.parametrize("source", ["feedbacks", "questions"])
@pytest.mark.parametrize("bad", ["error", "missing", "mixed", "id"])
def test_malformed_success_response_never_completes_the_list(local_db, source, bad, monkeypatch):
    async def transport(_client, method, url, label, *, retry, params):
        assert not retry
        page = {"error": False, "data": {source: []}}
        if bad == "error":
            page["error"] = True
        elif bad == "missing":
            page["data"] = {}
        else:
            page["data"][source] = [{"id": "valid"}, 42 if bad == "mixed" else {"id": ""}]
        return page
    monkeypatch.setattr(WBCaseClient, "_request", transport)
    result = read(local_db, source)
    assert result.get("partial") and result.get("error")
    with Session(local_db) as db:
        row = state(db, source)
        assert row.status == "error" and row.last_success_at is None and row.last_result_count == 0
        assert db.scalar(select(func.count()).select_from(model(source))) == 0


@pytest.mark.parametrize(("first_source", "other_source"), [("feedbacks", "questions"), ("questions", "feedbacks")])
def test_base_token_reserves_one_shared_request_before_starting_the_client(local_db, monkeypatch, first_source, other_source):
    # acc=1 is a basic token; this fixture contains no credentials.
    base = "fixture.eyJhY2MiOjF9.local"
    pages, clients = [], []
    original_enter = WBCaseClient.__aenter__
    async def enter(client):
        clients.append(True)
        return await original_enter(client)
    async def transport(_client, method, url, label, *, retry, params):
        assert params["take"] == 500 and retry is False
        pages.append(url.rsplit("/", 1)[1])
        return {"error": False, "data": {pages[-1]: []}}
    monkeypatch.setattr(WBCaseClient, "__aenter__", enter)
    monkeypatch.setattr(WBCaseClient, "_request", transport)
    first = read(local_db, first_source, token=base)
    assert first["partial"] and len(pages) == 1
    assert read(local_db, other_source, token=base)["skipped"] == "quota"
    assert len(clients) == 1 and pages == [first_source]
    with Session(local_db) as db:
        assert state(db, other_source) is None
        assert state(db, first_source).last_success_at is None
