from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import activity_journal, ai_settings, main
from app.database import Base
from app.models import Account, AIWorkItem, ReplyActionLog, ReplyDraft, ReviewSnapshot
from app.question_repository import QuestionSnapshot


def test_offline_draft_routing_and_operator_history(tmp_path, monkeypatch):
    a, b = "zhelezoglo", "darashina"
    engine = create_engine(f"sqlite:///{tmp_path / 'work.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)

    def database():
        with sessions() as db:
            yield db

    with sessions.begin() as db:
        for cabinet in (a, b):
            db.add(Account(id=cabinet, name=cabinet, token_env="TEST"))
            db.add(ReviewSnapshot(account_id=cabinet, feedback_id="shared", rating=4))
        db.add(QuestionSnapshot(account_id=a, question_id="q"))
    monkeypatch.setattr(main, "auth_session_factory", sessions)
    for dependency in (main.get_db, ai_settings.get_ai_db, activity_journal.get_journal_db):
        monkeypatch.setitem(main.app.dependency_overrides, dependency, database)
    client = TestClient(main.app, base_url="http://127.0.0.1:8810")
    review, question = "review_answers", "question_answers"
    request = {"agent": review, "account_id": a, "source_id": "shared", "request_id": str(uuid4())}
    route = "/api/ai-work/draft"
    assert client.post(route, json=request).status_code == 403
    assert client.get("/api/ai-work", params={"account_id": a}).status_code == 403
    assert client.post("/api/auth/setup", json={"login": "boss", "display_name": "Диспетчер",
                       "password": "secure-test-password"}).status_code == 201
    assert client.post(route, json=request).status_code == 409
    settings_url = "/api/ai-settings"
    for cabinet, agents in ((None, ["all", review, question]), (a, ["all", review, question]), (b, ["all", review])):
        for agent in agents:
            response = client.patch(settings_url, json={"scope": "account" if cabinet else "global",
                "account_id": cabinet, "agent": agent, "enabled": True, "expected_revision": 0})
            assert response.status_code == 200
    assert client.patch(settings_url, json={"scope": "global", "agent": "all", "enabled": False,
                                           "expected_revision": 0}).status_code == 409

    def draft(**overrides):
        return client.post(route, json={**request, **overrides})

    def policy(cabinet, agent, mode, revision=0):
        return client.patch(settings_url + "/unavailable", json={"scope": "account" if cabinet else "global",
            "account_id": cabinet, "agent": agent, "mode": mode, "expected_revision": revision})

    assert draft(agent=question, account_id=b, source_id="q").status_code == 404
    assert draft(agent=question, source_id="q", request_id=str(uuid4())).json()["status"] == "paused_unavailable"
    changed = policy(None, review, "handoff").json()
    assert changed["unavailable_policy"]["accounts"][a][review]["effective_mode"] == "handoff"
    assert changed["history"][0]["actor_name"] == "Диспетчер"
    assert policy(None, review, "pause").status_code == 409
    custom = policy(b, review, "pause").json()["unavailable_policy"]["accounts"][b][review]
    assert custom["effective_mode"] == "pause"
    row = draft().json()
    assert row["status"] == "needs_employee" and "feedback_id=shared" in row["href"]
    duplicate = str(uuid4())
    assert draft(request_id=duplicate).json()["id"] == row["id"]
    assert draft(account_id=b).status_code == 409
    other = draft(account_id=b, request_id=str(uuid4())).json()
    assert other["status"] == "paused_unavailable" and other["id"] != row["id"]
    inherited = policy(b, review, None, custom["revision"]).json()
    assert inherited["unavailable_policy"]["accounts"][b][review]["effective_mode"] == "handoff"
    queue = client.get("/api/ai-work", params={"account_id": a, "page_size": 1}).json()
    assert queue["total"] == 2 and queue["pages"] == 2
    close = "/api/ai-work/%d/resolve" % row["id"]
    assert client.post(close, json={"account_id": b}).status_code == 404
    closed = client.post(close, json={"account_id": a}).json()
    assert closed["status"] == "resolved" and closed["resolved_by"] == 1
    assert client.post(close, json={"account_id": a}).json()["resolved_at"] == closed["resolved_at"]
    assert draft(request_id=duplicate).json()["status"] == "resolved"
    assert draft(request_id=str(uuid4())).json()["id"] != row["id"]
    journal = client.get("/api/operations/activity", params={"module": "ai_settings"}).json()["items"]
    assert any(item["action"].startswith("Запрошен черновик") and item["actor_id"] == 1 for item in journal)
    assert any(item["result"] == "Локальная задача закрыта" for item in journal)
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(AIWorkItem)) == 4
        assert db.scalar(select(func.count()).select_from(ReplyActionLog)) == 0
        assert db.scalar(select(func.count()).select_from(ReplyDraft)) == 0
    engine.dispose()
