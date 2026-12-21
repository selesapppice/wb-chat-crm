"""AT-06: exercise the application's reader, local review API and incident monitor together."""

from datetime import datetime, timedelta, timezone

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import case_services, infrastructure, main, workspace_modules
from app.config import Settings
from app.database import Base
from app.models import Account, InfrastructureIncident
from read_cabinet_fixture import bind_fixture, fixture_token_for
from app.reporting import get_report_db


def test_saved_reviews_remain_readable_through_outage_and_single_recovery(tmp_path, monkeypatch, sign_in_pilot):
    # Synthetic provider with independently verified paging capability; not JWT inference.
    monkeypatch.setattr("app.wb_case_client.wb_quota_tier", lambda _: "personal")
    database_url = f"sqlite:///{tmp_path / 'recovery.db'}"
    engine = create_engine(database_url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    tokens = {key: fixture_token_for(key) for key in ("zhelezoglo", "darashina")}
    settings = Settings(_env_file=None, database_url=database_url, app_mode="live",
                        active_accounts="zhelezoglo,darashina", wb_token_zhelezoglo=tokens["zhelezoglo"],
                        wb_token_darashina=tokens["darashina"], wb_feedbacks_api_base_url="https://wb.invalid",
                        backup_enabled=False, backup_directory=str(tmp_path / "backups"), enable_internal_wb_capture=False)
    with factory.begin() as db:
        db.add_all([Account(id=key, name=key, token_env="TEST") for key in tokens])
        for key in tokens:
            bind_fixture(db,key)

    def database():
        with factory() as db:
            yield db

    for dependency in (main.get_db, get_report_db, workspace_modules.get_workspace_db):
        monkeypatch.setitem(main.app.dependency_overrides, dependency, database)
    monkeypatch.setattr(main, "SessionLocal", factory)
    monkeypatch.setattr(main, "auth_session_factory", factory)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(infrastructure, "get_settings", lambda: settings)
    monkeypatch.setattr(workspace_modules, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "case_sync_locks", {})
    for key in ("STARTED", "CHILD_STARTED", "RESTARTS", "FAILURE"):
        monkeypatch.delenv(f"WBCRM_SUPERVISOR_{key}", raising=False)
    # Keep the normal retry and cache gates. All three scheduled times are already in the past.
    clock = datetime.now(timezone.utc) - timedelta(hours=2)
    monkeypatch.setattr(case_services, "utcnow", lambda: clock)
    stage = "initial"
    calls = []

    async def local_wb(_client, request, **_kwargs):
        cabinet = next(key for key, token in tokens.items() if token == request.headers["authorization"])
        answered = request.url.params["isAnswered"]
        calls.append((cabinet, stage, answered))
        assert request.method == "GET" and request.url.host == "wb.invalid" and request.url.path == "/api/v1/feedbacks"
        if stage == "outage" and answered == "true":
            return httpx.Response(503, text="offline-test-diagnostic", request=request)
        rows = []
        if answered == "false":
            text = {"initial": f"Сохранено в {cabinet}", "outage": "Из незавершённого чтения",
                    "recovery": "Обновлено после восстановления"}[stage]
            rows.append({"id": "same-id", "text": text, "productValuation": 2})
            if stage == "initial":
                rows.append({"id": "earlier", "text": "Ранее сохранённый отзыв", "productValuation": 4})
        return httpx.Response(200, json={"data": {"feedbacks": rows}}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", local_wb)
    # The test drives one monitor interval at a time; application startup would start unrelated periodic jobs.
    client = TestClient(main.app, base_url="http://127.0.0.1:8810")

    def review(cabinet, number="same-id"):
        result = client.get("/api/workspace/reviews", params={"account_id": cabinet, "feedback_id": number})
        assert result.status_code == 200 and result.json()["total"] == 1
        return result.json()["items"][0]

    def refresh(cabinet):
        response = client.post(f"/api/source-status/{cabinet}/feedbacks/retry")
        assert response.status_code == 200, response.text
        return response.json()["result"]

    def monitor():
        # A second observer pass over the same source outcome cannot create another episode.
        for _ in range(2):
            infrastructure.inspect_and_record(factory, settings)
        response = client.get("/api/infrastructure/status")
        assert response.status_code == 200
        view = response.json()
        feedbacks = {cab["id"]: next(s for s in cab["sources"] if s["id"] == "feedbacks")
                     for cab in view["accounts"]}
        return feedbacks, view["notifications"]

    try:
        sign_in_pilot(client, factory, "manager")
        for cabinet in tokens:
            assert refresh(cabinet) == {"feedbacks": 2, "changed": True}
        original = review("zhelezoglo")
        other = review("darashina")
        earlier = review("zhelezoglo", "earlier")
        assert original["text"] == "Сохранено в zhelezoglo" and other["text"] == "Сохранено в darashina"
        initial, notices = monitor()
        assert notices == []

        stage = "outage"
        clock += timedelta(minutes=20)
        assert "503" in refresh("zhelezoglo")["error"]
        # A completed unanswered page is durable even if the answered page then fails.
        partial = review("zhelezoglo")
        assert partial["text"] == "Из незавершённого чтения"
        assert partial["first_version"]["text"] == original["text"]
        assert review("darashina") == other
        assert review("zhelezoglo", "earlier") == earlier
        failed, notices = monitor()
        assert failed["darashina"] == initial["darashina"]
        source = failed["zhelezoglo"]
        assert source["status"] == "error" and source["issue_code"] == "source_error"
        assert source["last_success_at"] == initial["zhelezoglo"]["last_success_at"] < source["last_failure_at"]
        assert [(n["account_id"], n["component"], n["status"]) for n in notices] == [
            ("zhelezoglo", "feedbacks", "active")]
        incident_key = notices[0]["key"]
        assert client.get("/api/infrastructure/notice").json()["latest_key"] == incident_key

        stage = "recovery"
        clock += timedelta(minutes=20)
        assert refresh("zhelezoglo") == {"feedbacks": 1, "changed": True}
        assert review("zhelezoglo")["text"] == "Обновлено после восстановления"
        assert review("zhelezoglo", "earlier") == earlier and review("darashina") == other
        recovered, notices = monitor()
        source = recovered["zhelezoglo"]
        assert recovered["darashina"] == initial["darashina"]
        assert source["status"] == "success" and source["issue_code"] is None
        assert failed["zhelezoglo"]["last_failure_at"] == source["last_failure_at"] < source["last_success_at"]
        assert [(n["key"], n["status"], n["resolved_at"]) for n in notices] == [
            (incident_key, "resolved", source["last_success_at"])]
        assert client.get("/api/infrastructure/notice").json()["active_count"] == 0
        with factory() as db:
            assert db.scalars(select(InfrastructureIncident)).one().resolved_at is not None
        assert {cab for cab, phase, _ in calls if phase != "initial"} == {"zhelezoglo"}
    finally:
        client.close()
        engine.dispose()
