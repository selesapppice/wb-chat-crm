"""Report authorship uses the login identity, never an editable employee name."""

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as main_module
from app import report_export, reporting
from app.case_services import account_data_revision
from app.database import Base
from app.models import Account, Chat, ManagerReport, ManagerReportRevision


def test_author_manager_legacy_and_excel_permissions(monkeypatch, owner_step_ready):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with sessions() as db:
        db.add(Account(id="zhelezoglo", name="Тестовый", token_env="Z", enabled=True))
        db.add(Account(id="darashina", name="Демо", token_env="D", enabled=True))
        for chat_id in (1, 2, 3):
            db.add(Chat(id=chat_id, account_id="zhelezoglo", wb_chat_id=f"z-{chat_id}", article="123"))
        db.commit()

    def test_db():
        with sessions() as db:
            yield db

    monkeypatch.setattr(main_module, "SessionLocal", sessions)
    monkeypatch.setattr(main_module, "auth_session_factory", sessions)
    for dependency in (main_module.get_db, reporting.get_report_db, report_export.get_export_db):
        main_module.app.dependency_overrides[dependency] = test_db
    try:
        boss = TestClient(main_module.app, base_url="http://127.0.0.1:8810")
        setup = boss.post("/api/auth/setup", json={
            "login": "boss", "display_name": "Руководитель", "password": "long-secret-password",
        })
        assert setup.status_code == 201
        boss_id = setup.json()["user"]["id"]
        added = boss.post("/api/auth/users", json={
            "login": "worker", "display_name": "Сотрудник", "password": "another-long-password",
            "role": "employee",
        })
        assert added.status_code == 201
        worker_id = added.json()["id"]
        worker = TestClient(main_module.app, base_url="http://127.0.0.1:8810")
        assert worker.post("/api/auth/login", json={
            "login": "worker", "password": "another-long-password",
        }).status_code == 200

        chat_url = "/api/chats/2"
        card_url = chat_url + "/case-card"
        for path in (chat_url, card_url):
            assert worker.get(path, params={"account_id": "darashina"}).status_code == 404
            summary = worker.get(path, params={"account_id": "zhelezoglo"}).json()["report_summary"]
            assert summary == {"id": None, "status": "missing", "can_view": True, "can_create": True, "can_edit": False,
                               "follow_up": {"pending": False, "message_id": None, "received_at": None}}
        with sessions() as db:
            assert db.scalars(select(ManagerReport)).all() == []
            initial_revision = account_data_revision(db, "zhelezoglo")
            other_revision = account_data_revision(db, "darashina")

        boss_report = boss.post("/api/chats/1/reports", json={"account_id": "zhelezoglo"})
        own_report = worker.post("/api/chats/2/reports", json={"account_id": "zhelezoglo"})
        assert boss_report.status_code == own_report.status_code == 201
        boss_report_id, own_report_id = boss_report.json()["id"], own_report.json()["id"]
        assert boss_report.json()["author_user_id"] == boss_id
        assert own_report.json()["author_user_id"] == worker_id
        assert own_report.json()["employee_name"] == "Сотрудник"
        for client, chat_id, editable in ((worker, 1, False), (boss, 2, True), (worker, 2, True)):
            path = f"/api/chats/{chat_id}"
            detail = client.get(path).json()["report_summary"]
            assert client.get(path + "/case-card", params={"account_id": "zhelezoglo"}).json()["report_summary"] == detail
            if not editable:
                assert detail["status"] == "restricted" and detail["can_view"] is False
                continue
            assert detail["id"] == (boss_report_id if chat_id == 1 else own_report_id)
            assert detail["status"] == "draft" and detail["can_edit"] is editable and not detail["can_create"]
        with sessions() as db:
            created_revision = account_data_revision(db, "zhelezoglo")
            assert created_revision != initial_revision
            assert account_data_revision(db, "darashina") == other_revision
        assert worker.get(f"/api/reports/{boss_report_id}?account_id=zhelezoglo").status_code == 404
        assert worker.get(f"/api/reports/{own_report_id}?account_id=zhelezoglo").json()["can_edit"] is True

        # Changing a display field cannot make the employee the author of another report.
        assert worker.patch(f"/api/reports/{own_report_id}", json={
            "account_id": "zhelezoglo", "employee_name": "Руководитель",
        }).status_code == 200
        assert worker.patch(f"/api/reports/{boss_report_id}", json={
            "account_id": "zhelezoglo", "comment": "not mine",
        }).status_code == 403
        assert boss.patch(f"/api/reports/{own_report_id}", json={
            "account_id": "zhelezoglo", "comment": "manager correction",
        }).status_code == 200
        with sessions() as db:
            assert account_data_revision(db, "zhelezoglo") != created_revision
            assert account_data_revision(db, "darashina") == other_revision

        operation = worker.post(f"/api/reports/{own_report_id}/operations", json={
            "account_id": "zhelezoglo", "client_key": "worker-operation-1",
            "operation_date": "2026-12-05", "operation_type": "in_lk",
            "amount_kopecks": 150_000, "return_request_number": "claim-1",
        })
        assert operation.status_code == 201
        operation_id = operation.json()["id"]
        assert worker.post(f"/api/reports/{boss_report_id}/operations", json={
            "account_id": "zhelezoglo", "client_key": "worker-operation-2",
            "operation_date": "2026-12-05", "operation_type": "in_lk",
            "amount_kopecks": 150_000, "return_request_number": "claim-2",
        }).status_code == 403
        assert boss.post(f"/api/reports/{own_report_id}/operations/{operation_id}/void", json={
            "account_id": "zhelezoglo",
        }).status_code == 200
        history = boss.get(f"/api/reports/{own_report_id}/history?account_id=zhelezoglo").json()["history"]
        assert {event["actor_user_id"] for event in history} == {boss_id, worker_id}
        assert all(event["actor_name"] in {"Руководитель", "Сотрудник"} for event in history)

        with sessions() as db:
            db.add(ManagerReport(account_id="zhelezoglo", chat_id=3, author_user_id=None,
                                 employee_name="Старый отчёт"))
            db.commit()
            legacy_id = db.scalar(select(ManagerReport.id).where(ManagerReport.chat_id == 3))
        assert worker.get(f"/api/reports/{legacy_id}?account_id=zhelezoglo").status_code == 404
        assert worker.patch(f"/api/reports/{legacy_id}", json={
            "account_id": "zhelezoglo", "comment": "legacy",
        }).status_code == 403
        assert boss.patch(f"/api/reports/{legacy_id}", json={
            "account_id": "zhelezoglo", "comment": "manager owns legacy correction",
        }).status_code == 200
        assert worker.get("/api/report-export.xlsx?account_id=zhelezoglo").status_code == 403
        assert boss.get("/api/report-export.xlsx?account_id=zhelezoglo").status_code == 200
        with sessions() as db:
            assert db.scalar(select(ManagerReportRevision.actor_user_id).where(
                ManagerReportRevision.report_id == legacy_id,
            )) == boss_id
    finally:
        for dependency in (main_module.get_db, reporting.get_report_db, report_export.get_export_db):
            main_module.app.dependency_overrides.pop(dependency, None)
        engine.dispose()
