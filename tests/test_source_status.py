"""Source retries use mocked workers and a disposable local SQLite database."""

import asyncio
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app import main as main_module
from app import case_services, services
from app.config import Settings
from app.database import Base, migrate_sqlite_schema
from read_cabinet_fixture import bind_fixture, fixture_token_for
from app.models import Account, SyncLog, SyncState
from app.source_status import source_panel


def test_source_panel_keeps_last_success_and_retries_only_requested_reader(tmp_path, monkeypatch, sign_in_pilot):
    engine = create_engine(f"sqlite:///{tmp_path / 'sources.sqlite3'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    config = Settings(_env_file=None, app_mode="live", active_accounts="zhelezoglo",
                      wb_token_zhelezoglo=fixture_token_for("zhelezoglo"))
    monkeypatch.setattr(main_module, "settings", config)
    monkeypatch.setattr(main_module, "SessionLocal", sessions)
    monkeypatch.setattr(main_module, "auth_session_factory", sessions)
    now = datetime.now(timezone.utc)
    with sessions.begin() as db:
        db.add(Account(id="zhelezoglo", name="Тестовый", token_env="TEST_ONLY"))
        bind_fixture(db, "zhelezoglo")
        db.add(SyncState(account_id="zhelezoglo", source="feedbacks", status="error",
                         last_sync_at=now - timedelta(minutes=26),
                         last_success_at=now - timedelta(hours=2),
                         last_result_count=42, last_changed=True,
                         last_error="WB API 500: временно недоступен"))
        # A question read consumed the next shared turn; feedbacks are now eligible.
        db.add(SyncState(account_id="zhelezoglo", source="questions", status="success",
                         last_sync_at=now - timedelta(minutes=13)))
        db.add(SyncState(account_id="zhelezoglo", source="returns", status="success",
                         last_sync_at=now - timedelta(minutes=1),
                         last_success_at=now - timedelta(minutes=1),
                         last_result_count=4, last_changed=False))

    def test_db():
        with sessions() as db:
            yield db

    calls = []

    def fake_reader(account_id, source):
        calls.append((account_id, source))
        return {source: 2, "changed": False}

    monkeypatch.setattr(main_module, "run_source_in_worker", fake_reader)
    main_module.app.dependency_overrides[main_module.get_db] = test_db
    try:
        client = TestClient(main_module.app, base_url="http://127.0.0.1:8810")
        assert client.post("/api/source-status/zhelezoglo/feedbacks/retry").status_code == 401
        sign_in_pilot(client, sessions)
        assert client.post("/api/source-status/zhelezoglo/feedbacks/retry").status_code == 403
        assert client.post("/api/auth/logout").is_success
        client.cookies.clear()
        sign_in_pilot(client, sessions, "manager")
        panel = client.get("/api/source-status").json()["accounts"][0]
        sources = {row["id"]: row for row in panel["sources"]}
        assert panel["token_configured"] is True
        assert sources["feedbacks"]["status"] == "error"
        assert sources["feedbacks"]["last_success_at"] != sources["feedbacks"]["last_attempt_at"]
        assert sources["feedbacks"]["age_seconds"] >= 7190
        assert sources["feedbacks"]["last_result_count"] == 42
        assert sources["feedbacks"]["can_retry"] is True
        assert sources["returns"]["status"] == "success"
        assert sources["returns"]["can_retry"] is False
        assert sources["adspower_f12"]["can_retry"] is False
        assert client.post("/api/source-status/zhelezoglo/adspower_f12/retry").status_code == 409
        assert client.post("/api/source-status/zhelezoglo/returns/retry").status_code == 409
        response = client.post("/api/source-status/zhelezoglo/feedbacks/retry")
        assert response.status_code == 200, response.text
        assert calls == [("zhelezoglo", "feedbacks")]
        assert client.post("/api/source-status/darashina/feedbacks/retry").status_code == 404
    finally:
        main_module.app.dependency_overrides.pop(main_module.get_db, None)
        engine.dispose()


def test_429_cooldown_is_per_source_and_never_calls_worker(tmp_path, monkeypatch, sign_in_pilot):
    engine = create_engine(f"sqlite:///{tmp_path / 'rate.sqlite3'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    config = Settings(_env_file=None, app_mode="live", active_accounts="zhelezoglo",
                      wb_token_zhelezoglo=fixture_token_for("zhelezoglo"))
    monkeypatch.setattr(main_module, "settings", config)
    monkeypatch.setattr(main_module, "SessionLocal", sessions)
    monkeypatch.setattr(main_module, "auth_session_factory", sessions)
    with sessions.begin() as db:
        bind_fixture(db, "zhelezoglo")
        db.add(Account(id="zhelezoglo", name="Тестовый", token_env="TEST_ONLY"))
        db.add(SyncState(account_id="zhelezoglo", source="feedbacks", status="error",
                         last_sync_at=datetime.now(timezone.utc) - timedelta(minutes=20),
                         last_error="WB API 429: лимит отзывов"))
    calls = []
    monkeypatch.setattr(main_module, "run_source_in_worker", lambda *args: calls.append(args))

    def test_db():
        with sessions() as db:
            yield db

    main_module.app.dependency_overrides[main_module.get_db] = test_db
    try:
        client = TestClient(main_module.app, base_url="http://127.0.0.1:8810")
        sign_in_pilot(client, sessions, "manager")
        sources = {row["id"]: row for row in client.get("/api/source-status").json()["accounts"][0]["sources"]}
        assert sources["feedbacks"]["can_retry"] is False
        assert sources["feedbacks"]["retry_at"] is not None
        assert sources["returns"]["can_retry"] is True
        assert client.post("/api/source-status/zhelezoglo/feedbacks/retry").status_code == 409
        assert calls == []
    finally:
        main_module.app.dependency_overrides.pop(main_module.get_db, None)
        engine.dispose()


def test_old_sync_state_migrates_success_time_without_inventing_error_success(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.sqlite3'}")
    with engine.begin() as db:
        db.execute(text("CREATE TABLE sync_state (id INTEGER PRIMARY KEY, account_id TEXT, source TEXT, status TEXT, last_sync_at DATETIME)"))
        db.execute(text("INSERT INTO sync_state VALUES (1, 'zhelezoglo', 'feedbacks', 'success', '2026-12-01 10:00:00')"))
        db.execute(text("INSERT INTO sync_state VALUES (2, 'zhelezoglo', 'returns', 'error', '2026-12-02 10:00:00')"))
        db.execute(text("INSERT INTO sync_state VALUES (3, 'zhelezoglo', 'questions', 'running', '2026-12-02 10:00:00')"))
        db.execute(text("INSERT INTO sync_state VALUES (4, 'darashina', 'feedbacks', 'partial', '2026-12-02 10:00:00')"))
    migrate_sqlite_schema(engine)
    migrate_sqlite_schema(engine)
    with engine.connect() as db:
        rows = db.execute(text("SELECT source, last_success_at, last_result_count FROM sync_state ORDER BY id")).all()
    assert rows[0][0] == "feedbacks" and rows[0][1] is not None and rows[0][2] is None
    assert rows[1] == ("returns", None, None)
    assert rows[2:] == [("questions", None, None), ("feedbacks", None, None)]
    engine.dispose()


def test_partial_chat_cycle_keeps_previous_full_success(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'chat-cycles.sqlite3'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    config = Settings(_env_file=None, app_mode="live", active_accounts="zhelezoglo",
                      wb_token_zhelezoglo=fixture_token_for("zhelezoglo"))
    now = datetime.now(timezone.utc)
    with sessions.begin() as db:
        bind_fixture(db, "zhelezoglo")
        db.add(Account(id="zhelezoglo", name="Тестовый", token_env="TEST_ONLY",
                       status="partial", last_sync_at=now - timedelta(minutes=2),
                       last_error="История сообщений пока неполная"))
        db.add_all([
            SyncLog(account_id="zhelezoglo", status="success",
                    started_at=now - timedelta(hours=2, minutes=1),
                    finished_at=now - timedelta(hours=2),
                    chats_received=150, events_received=400),
            SyncLog(account_id="zhelezoglo", status="success", error="legacy failed",
                    started_at=now - timedelta(minutes=10), finished_at=now - timedelta(minutes=9)),
            SyncLog(account_id="zhelezoglo", status="partial",
                    started_at=now - timedelta(minutes=3),
                    finished_at=now - timedelta(minutes=2),
                    chats_received=8, events_received=12),
        ])
    with sessions() as db:
        chat = next(row for row in source_panel(db, config, manager=True)["accounts"][0]["sources"]
                    if row["id"] == "chat_snapshot")
    assert chat["status"] == "partial"
    assert datetime.fromisoformat(chat["last_success_at"]) == now - timedelta(hours=2)
    assert datetime.fromisoformat(chat["last_attempt_at"]) == now - timedelta(minutes=2)
    assert chat["checks"]["last_success_at"] == chat["last_success_at"]
    assert chat["checks"]["recent_gaps"][0]["partial_attempts"] == 1
    assert chat["checks"]["recent_gaps"][0]["failed_attempts"] == 1
    assert chat["last_result_count"] == 8
    assert "Частично" in chat["result_label"] and "12 событий" in chat["result_label"]
    engine.dispose()


def test_chat_freshness_uses_open_and_idle_cabinet_thresholds(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'chat-freshness.sqlite3'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    config = Settings(_env_file=None, app_mode="live", active_accounts="zhelezoglo,darashina,pobeda",
                      wb_token_zhelezoglo=fixture_token_for("zhelezoglo"), wb_token_darashina=fixture_token_for("darashina"),
                      wb_token_pobeda=fixture_token_for("pobeda"))
    now = datetime.now(timezone.utc)
    monkeypatch.setattr("app.watch_state.is_hot", lambda account_id, _ttl: account_id == "zhelezoglo")
    with sessions.begin() as db:
        for account_id in ("zhelezoglo", "darashina", "pobeda"):
            bind_fixture(db, account_id)
            db.add(Account(id=account_id, name=account_id, token_env="TEST", status="connected"))
        for account_id in ("zhelezoglo", "darashina"):
            db.add(SyncLog(account_id=account_id, status="success", started_at=now - timedelta(minutes=5, seconds=1),
                           finished_at=now - timedelta(minutes=5), chats_received=1, events_received=0))
    with sessions() as db:
        accounts = source_panel(db, config, manager=True, now=now)["accounts"]
    chats = {account["id"]: next(row for row in account["sources"] if row["id"] == "chat_snapshot")
             for account in accounts}
    assert chats["zhelezoglo"]["freshness"] == "stale"
    assert chats["darashina"]["freshness"] == "fresh"
    assert chats["pobeda"]["freshness"] == "unconfirmed"
    assert "новых событий не сохранено" in chats["darashina"]["result_label"]
    assert chats["zhelezoglo"]["status"] == "success"
    engine.dispose()


def test_background_chat_and_feedback_wait_after_429(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'background-limit.sqlite3'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    config = Settings(_env_file=None, app_mode="live", active_accounts="zhelezoglo",
                      wb_token_zhelezoglo=fixture_token_for("zhelezoglo"))
    now = datetime.now(timezone.utc)
    with sessions.begin() as db:
        bind_fixture(db, "zhelezoglo")
        db.add(Account(id="zhelezoglo", name="Тестовый", token_env="TEST_ONLY",
                       status="error", last_error="WB API 429: лимит Chat API"))
        db.add(SyncState(account_id="zhelezoglo", source="feedbacks", status="error",
                         last_sync_at=now - timedelta(minutes=2), last_error="WB API 429: лимит отзывов"))
        db.add(SyncLog(account_id="zhelezoglo", status="error", started_at=now - timedelta(minutes=2),
                       finished_at=now - timedelta(minutes=2)))

    class ForbiddenNetwork:
        def __init__(self, *args, **kwargs):
            raise AssertionError("A 429 pause must not create an API client")

    monkeypatch.setattr(services, "WBChatClient", ForbiddenNetwork)
    monkeypatch.setattr(case_services, "WBCaseClient", ForbiddenNetwork)
    with sessions() as db:
        assert asyncio.run(services.sync_account(db, config, "zhelezoglo"))["status"] == "backoff"
    with sessions() as db:
        assert asyncio.run(case_services.sync_feedback_cache(db, config, "zhelezoglo", "mock-local-token"))["skipped"] is True
    engine.dispose()


def test_unexpected_reader_error_is_recorded_without_exposing_token(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'reader-error.sqlite3'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    config = Settings(_env_file=None, app_mode="live", active_accounts="zhelezoglo",
                      wb_token_zhelezoglo=fixture_token_for("zhelezoglo"))
    with sessions.begin() as db:
        bind_fixture(db, "zhelezoglo")
        db.add(Account(id="zhelezoglo", name="Тестовый", token_env="TEST_ONLY"))

    async def broken_reader(*_args):
        raise RuntimeError("network error: " + config.wb_token_zhelezoglo)

    monkeypatch.setattr(main_module, "settings", config)
    monkeypatch.setattr(main_module, "SessionLocal", sessions)
    monkeypatch.setattr(main_module, "sync_one_official_source", broken_reader)
    result = main_module.run_source_in_worker("zhelezoglo", "feedbacks")
    assert config.wb_token_zhelezoglo not in result["error"]
    with sessions() as db:
        row = db.query(SyncState).filter_by(account_id="zhelezoglo", source="feedbacks").one()
        assert row.status == "error" and row.last_sync_at is not None
        assert config.wb_token_zhelezoglo not in row.last_error
    engine.dispose()


def test_background_failure_preserves_success_and_continues_questions(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'background-error.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    config = Settings(_env_file=None, app_mode="live")
    previous = datetime.now(timezone.utc) - timedelta(hours=2)
    observed = []

    async def unchanged(*args):
        return {"changed": False}

    async def broken(*args):
        raise RuntimeError("WB API 503 mock-test-token")

    async def questions(*args):
        observed.append("questions")
        return {"questions": 4, "changed": True}

    for name in ("sync_return_cache", "sync_return_history_cache", "sync_product_cache", "sync_order_cache",
                 "sync_item_rating", "sync_order_feed", "sync_catalog_cache"):
        monkeypatch.setattr(case_services, name, unchanged)
    monkeypatch.setattr(case_services, "sync_feedback_cache", broken)
    monkeypatch.setattr(case_services, "sync_question_cache", questions)
    with sessions.begin() as db:
        db.add(Account(id="zhelezoglo", name="Кабинет", token_env="TEST"))
        db.add(SyncState(account_id="zhelezoglo", source="feedbacks", last_success_at=previous,
                         cursor="prior-checkpoint", last_result_count=42, status="running"))
    try:
        with sessions() as db:
            result = asyncio.run(case_services.enrich_account_case_data(db, config, "zhelezoglo", "mock-test-token"))
        assert observed == ["questions"]
        assert result["status"] == "partial" and result["changed"]
        with sessions() as db:
            row = db.query(SyncState).filter_by(account_id="zhelezoglo", source="feedbacks").one()
            assert row.status == "error" and "503" in row.last_error and "mock-test-token" not in row.last_error
            assert row.last_success_at.replace(tzinfo=timezone.utc) == previous
            assert row.cursor == "prior-checkpoint" and row.last_result_count == 42
    finally:
        engine.dispose()
