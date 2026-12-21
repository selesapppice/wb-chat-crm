import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import infrastructure as infra
from app import local_backup
from app.config import Settings
from app.database import Base
from app.models import (Account, AISetting, ChatSendReceipt, InfrastructureIncident, ReplyActionLog, ReturnActionLog, ReturnScanProgress,
                        ReturnSnapshot, SyncLog, SyncState)
from app.reporting import get_report_db
from app.user_auth import Principal
from app.access_control import PRESETS
from tools.run_local_crm import supervise


@pytest.fixture
def local(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path/'infrastructure.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    config = Settings(_env_file=None, app_mode="live", enable_internal_wb_capture=False, backup_enabled=True)
    monkeypatch.setattr(infra, "get_settings", lambda: config)
    backup = {"status": "verified", "label": "Проверено", "reason": "auto",
              "last_success_at": datetime(2026, 12, 1, tzinfo=timezone.utc), "last_failure_at": None, "restore_held": False}
    monkeypatch.setattr(infra, "_backup", lambda db, settings: backup.copy())
    with factory() as db:
        db.add_all([Account(id="zhelezoglo", name="SECRET-LOGIN", token_env="TEST", status="connected"),
                    Account(id="darashina", name="D", token_env="TEST", status="ready"),
                    Account(id="pobeda", name="PRIVATE-CAB", token_env="TEST", status="error"),
                    SyncState(account_id="zhelezoglo", source="feedbacks", status="error",
                              last_error="HTTP 401 SECRET-TOKEN /home/PRIVATE user@private.test",
                              last_sync_at=datetime(2026, 12, 2), last_success_at=datetime(2026, 12, 1)),
                    SyncState(account_id="darashina", source="catalog", status="running", cursor="PRIVATE-CURSOR"),
                    SyncLog(account_id="zhelezoglo", started_at=datetime(2026, 11, 25), finished_at=datetime(2026, 11, 25),
                            status="error", error="SECRET-CHAT"),
                    ReturnSnapshot(id=3, account_id="zhelezoglo", request_number="SECRET-NUMBER"),
                    ReturnActionLog(id=5, return_snapshot_id=3, account_id="zhelezoglo", request_number="SECRET-NUMBER",
                                    action="reject", comment="SECRET-COMMENT", status="indeterminate",
                                    requested_at=datetime(2026, 12, 1), completed_at=datetime(2026, 12, 1)),
                    ReplyActionLog(id=6, account_id="darashina", kind="question", source_id="SECRET-ID", text_sha256="SECRET-HASH",
                                   error="SECRET-REPLY", status="pending", created_at=datetime(2026, 11, 30),
                                   updated_at=datetime(2026, 11, 30)),
                    ReturnScanProgress(account_id="zhelezoglo", progress_json='{"private":"SECRET-PROGRESS"}')])
        db.commit()
    monkeypatch.setattr(infra, "PROCESS_STARTED", datetime(2026, 12, 2, tzinfo=timezone.utc))
    for key in ("STARTED", "CHILD_STARTED", "RESTARTS", "FAILURE"):
        monkeypatch.delenv("WBCRM_SUPERVISOR_" + key, raising=False)
    yield factory, config, backup
    engine.dispose()


def test_read_only_health_dedup_and_proven_recovery(local):
    factory, settings, backup = local
    with factory() as db:
        status = infra.infrastructure_status(db, settings)
        assert db.scalar(select(func.count()).select_from(InfrastructureIncident)) == 0
        assert status["status"] == "attention" and status["sqlite"]["size_bytes"] > 0
        assert status["supervisor"]["restart_count"] is None
        assert {a["id"] for a in status["accounts"]} == {"zhelezoglo", "darashina"}
        projected = next(a for a in status["accounts"] if a["id"] == "zhelezoglo")["sources"]
        seller_catalog = next(s for s in projected if s["id"] == "seller_product_catalog")
        assert seller_catalog["label"] and seller_catalog["label"] != "Источник данных"
        text = json.dumps(status, default=str)
        assert all(part not in text for part in ("SECRET", "PRIVATE", "pobeda", "private.test", ".db"))
        notices = status["notifications"]
        assert len(notices) == 3 and all(n["status"] == "active" for n in notices)
        assert {n["component"] for n in notices} == {"feedbacks", "return_decision", "question_reply"}
        assert len({n["key"] for n in notices}) == 3
        sources = {r["id"]: r for r in status["accounts"][0]["sources"]}
        assert sources["feedbacks"]["issue_code"] == "source_access" and sources["feedbacks"]["http_status"] == 401
        assert sources["feedbacks"]["last_success_at"].day == 1 and sources["feedbacks"]["last_failure_at"].day == 2
        assert sources["chat_snapshot"]["last_failure_at"].day == 25
        assert {r["kind"] for r in status["queues"] if r["status"] == "checkpoint"} == {"return_scan", "catalog"}
        assert all(r["count"] is None for r in status["queues"] if r["kind"] == "chat_message")
    infra.inspect_and_record(factory, settings)
    infra.inspect_and_record(factory, settings)
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(InfrastructureIncident)) == 3
        prior_keys = {i["key"] for i in infra.infrastructure_status(db, settings)["notifications"]}
        db.get(ReplyActionLog, 6).status = "verified"
        db.get(ReplyActionLog, 6).updated_at = datetime(2026, 12, 3)
        source = db.scalar(select(SyncState).where(SyncState.source == "feedbacks"))
        source.status, source.last_error = "running", None
        db.commit()
    infra.inspect_and_record(factory, settings)
    with factory() as db:
        active = db.scalars(select(InfrastructureIncident.component).where(InfrastructureIncident.open_key.is_not(None))).all()
        assert set(active) == {"feedbacks", "return_decision"}
        source = db.scalar(select(SyncState).where(SyncState.source == "feedbacks"))
        source.status = "success"
        source.last_sync_at = source.last_success_at = datetime(2026, 12, 4)
        db.commit()
    backup["restore_held"] = True
    infra.inspect_and_record(factory, settings)
    with factory() as db:
        current = infra.infrastructure_status(db, settings)
        assert {n["component"] for n in current["notifications"] if n["status"] == "active"} == {"backup", "return_decision"}
        assert {n["key"] for n in current["notifications"] if n["component"] != "backup"} == prior_keys
        source = db.scalar(select(SyncState).where(SyncState.source == "feedbacks"))
        source.status, source.last_sync_at = "error", datetime(2026, 12, 5)
        db.commit()
    backup["restore_held"] = False
    infra.inspect_and_record(factory, settings)
    with factory() as db:
        events = infra.infrastructure_status(db, settings)["notifications"]
        recurrence = [n for n in events if n["component"] == "feedbacks"]
        assert [(n["status"], n["first_seen_at"].day) for n in recurrence] == [("active", 5), ("resolved", 2)]
        assert len({n["key"] for n in recurrence}) == 2


def test_stale_backup_opens_incident_and_fresh_backup_resolves_it(local):
    factory, settings, backup = local
    backup["status"] = "stale"
    infra.inspect_and_record(factory, settings)
    with factory() as db:
        incident = db.scalar(select(InfrastructureIncident).where(InfrastructureIncident.open_key == "backup"))
        assert incident is not None and incident.issue_code == "backup_stale"
    backup["status"] = "verified"
    backup["last_success_at"] = datetime.now(timezone.utc)
    infra.inspect_and_record(factory, settings)
    with factory() as db:
        incident = db.scalar(select(InfrastructureIncident).where(InfrastructureIncident.condition_key == "backup"))
        assert incident.open_key is None and incident.resolved_at is not None


def test_missing_backup_creates_incident_until_copy_is_recorded(local):
    factory, settings, backup = local
    backup.update(status="unknown", last_success_at=None)
    infra.inspect_and_record(factory, settings)
    with factory() as db:
        incident = db.scalar(select(InfrastructureIncident).where(InfrastructureIncident.open_key == "backup"))
        assert incident is not None and incident.issue_code == "backup_unconfirmed"
    backup.update(status="recorded", last_success_at=datetime.now(timezone.utc) - timedelta(minutes=10))
    infra.inspect_and_record(factory, settings)
    with factory() as db:
        incident = db.scalar(select(InfrastructureIncident).where(InfrastructureIncident.condition_key == "backup"))
        assert incident.open_key is None and incident.resolved_at is not None


def test_missing_backup_does_not_open_incident_when_backups_disabled(local):
    factory, settings, backup = local
    settings.backup_enabled = False
    backup.update(status="unknown", last_success_at=None)
    infra.inspect_and_record(factory, settings)
    with factory() as db:
        assert db.scalar(select(InfrastructureIncident).where(InfrastructureIncident.condition_key == "backup")) is None


def test_stale_backup_status_survives_infrastructure_projection(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path/'projection.db'}")
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(local_backup, "backup_status", lambda *_: {
        "status": "stale", "last_success_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
        "last_failure_at": None, "restore_held": False, "path": "SECRET",
    })
    with factory() as db:
        result = infra._backup(db, Settings(_env_file=None))
        assert result["status"] == "stale" and result["label"] == "Резервная копия устарела"
        assert "SECRET" not in str(result)
    engine.dispose()


def test_notice_uses_only_saved_incidents_and_roles(local, monkeypatch):
    factory, settings, _ = local
    app = FastAPI()
    app.include_router(infra.router)
    def database():
        with factory() as db:
            yield db
    app.dependency_overrides[get_report_db] = database
    @app.middleware("http")
    async def authorize_test_request(request: Request, call_next):
        if role := request.headers.get("x-test-role"):
            granted = request.headers.get("x-test-permissions")
            request.state.auth_user = Principal(1, "tester", "Тест", role,
                                                permissions=PRESETS[role] if granted is None else frozenset(granted.split(",")))
        return await call_next(request)
    client = TestClient(app)
    try:
        for path in ("/api/infrastructure/status", "/api/infrastructure/notice"):
            assert client.get(path).status_code == 403
            assert client.get(path, headers={"x-test-role": "employee"}).status_code == 403
            assert client.get(path, headers={"x-test-role": "manager", "x-test-permissions": "chats,reports"}).status_code == 403
            assert client.get(path, headers={"x-test-role": "developer"}).status_code == 200
            assert client.get(path, headers={"x-test-role": "manager"}).status_code == 200
        result = client.get("/api/infrastructure/notice", headers={"x-test-role": "developer"})
        assert result.json() == {"active_count": 0, "latest_key": None, "latest_at": None, "title": None}
        assert result.headers["cache-control"] == "no-store"
        infra.inspect_and_record(factory, settings)
        monkeypatch.setattr(infra, "_snapshot", lambda *_args: pytest.fail("notice recomputed infrastructure"))
        first = client.get("/api/infrastructure/notice", headers={"x-test-role": "manager"}).json()
        second = client.get("/api/infrastructure/notice", headers={"x-test-role": "manager"}).json()
        assert first == second and first["active_count"] == 3 and first["latest_key"].startswith("source:zhelezoglo:feedbacks@")
    finally:
        client.close()


def test_ai_all_four_gates_and_exact_chat_receipts(local):
    factory, settings, _ = local
    with factory() as db:
        db.add_all([AISetting(key=k, enabled=True) for k in ("global.all", "global.review_answers",
                   "account.zhelezoglo.all", "account.darashina.review_answers")])
        db.add_all([ChatSendReceipt(account_id=acc, wb_chat_id="SECRET-BUYER", request_id="SECRET-REQUEST",
                                    text_sha256="SECRET-HASH", status=state, created_at=datetime(2026, 12, 1),
                                    updated_at=datetime(2026, 12, 1))
                    for acc, state in (("zhelezoglo", "indeterminate"), ("darashina", "sent"))])
        db.commit()
        initial = infra.infrastructure_status(db, settings)
        assert initial["ai"]["status"] == "not_connected" and initial["ai"]["requested_count"] == 0
        assert not any(n["component"] == "ai" for n in initial["notifications"])
        queues = [q for q in initial["queues"] if q["kind"] == "chat_message"]
        assert {(q["account_id"], q["count"], q["status"]) for q in queues} == {
            ("darashina", 0, "clear"), ("zhelezoglo", 1, "indeterminate")}
        assert not any(t in json.dumps(initial, default=str) for t in ("SECRET", "PRIVATE"))
        db.add_all([AISetting(key=k, enabled=True) for k in ("account.zhelezoglo.review_answers", "account.darashina.all")])
        db.commit()
    infra.inspect_and_record(factory, settings)
    infra.inspect_and_record(factory, settings)
    with factory() as db:
        signal = infra.infrastructure_status(db, settings)
        assert signal["ai"]["status"] == "unavailable" and signal["ai"]["requested_count"] == 2
        assert [n["status"] for n in signal["notifications"] if n["component"] == "ai"] == ["active"]
        db.get(AISetting, "global.all").enabled = False
        receipt = db.get(ChatSendReceipt, ("zhelezoglo", "SECRET-BUYER", "SECRET-REQUEST"))
        receipt.status, receipt.updated_at = "sent", datetime(2026, 12, 3)
        db.commit()
    infra.inspect_and_record(factory, settings)
    with factory() as db:
        final = infra.infrastructure_status(db, settings)
        assert final["ai"]["status"] == "not_connected"
        assert {n["component"]: n["status"] for n in final["notifications"] if n["component"] in ("ai", "chat_message")
                } == {"ai": "resolved", "chat_message": "resolved"}
        assert all(q["count"] == 0 and q["coverage_start_at"].day == 1 for q in final["queues"] if q["kind"] == "chat_message")


def test_backup_projection_rejects_unexpected_diagnostic_content(tmp_path, monkeypatch):
    from app import local_backup

    engine = create_engine(f"sqlite:///{tmp_path/'backup.db'}")
    try:
        with sessionmaker(bind=engine)() as db:
            monkeypatch.setattr(local_backup, "backup_status", lambda *_: {
                "status": "failed", "label": "PRIVATE-DIR", "reason": "PRIVATE-ERROR",
                "restore_id": "PRIVATE-ID", "restore_held": True, "last_failure_at": "PRIVATE-DATE"})
            result = infra._backup(db, None)
            assert result["status"] == "failed" and result["restore_held"] is True
            assert result["reason"] is None and result["last_failure_at"] is None and "PRIVATE" not in repr(result)
    finally:
        engine.dispose()


def test_supervisor_reports_only_observed_restarts(monkeypatch):
    starts = []
    def run(_cmd, **kwargs):
        starts.append(kwargs["env"])
        return SimpleNamespace(returncode=1 if len(starts) == 1 else 0)
    assert supervise(8810, run=run, available=lambda *_: True, sleep=lambda _: None) == 0
    for key, value in starts[1].items():
        if key.startswith("WBCRM_SUPERVISOR_"):
            monkeypatch.setenv(key, value)
    info = infra.supervisor_status()
    assert info["status"] == "managed_start" and info["restart_count"] == 1
    assert info["started_at"] <= info["last_failure_at"] <= info["child_started_at"]
