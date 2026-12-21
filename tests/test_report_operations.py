"""Financial facts and corrections stay tied to one report and one cabinet."""

from datetime import date
from io import BytesIO
from zipfile import ZipFile

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.main import app, get_db
from app.models import Account, Chat, ManagerReport, ManagerReportOperation, ManagerReportRevision
from app.report_export import get_export_db
from app.report_operations import backfill_report_history
from app.reporting import get_report_db


def _client():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([
            Account(id="zhelezoglo", name="Тестовый", token_env="Z", enabled=True),
            Account(id="darashina", name="Демо", token_env="D", enabled=True),
        ])
        db.add(Chat(id=1, account_id="zhelezoglo", wb_chat_id="z-1", article="123", product="Блендер"))
        db.commit()

    def test_db():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_report_db] = test_db
    return engine, TestClient(app, base_url="http://127.0.0.1:8810")


def _close(engine):
    app.dependency_overrides.pop(get_report_db, None)
    engine.dispose()


def test_two_actual_operations_retry_correction_void_and_account_scope():
    engine, client = _client()
    try:
        report_id = client.post("/api/chats/1/reports", json={"account_id": "zhelezoglo"}).json()["id"]
        first = {"account_id": "zhelezoglo", "client_key": "operation-one",
                 "operation_date": "2026-12-03", "operation_type": "in_lk",
                 "amount_kopecks": 100_000, "return_request_number": "claim-1"}
        second = {"account_id": "zhelezoglo", "client_key": "operation-two",
                  "operation_date": "2026-12-04", "operation_type": "outside_lk",
                  "amount_kopecks": 250_000, "return_phone": "+70000000000"}
        op1 = client.post(f"/api/reports/{report_id}/operations", json=first)
        op2 = client.post(f"/api/reports/{report_id}/operations", json=second)
        assert op1.status_code == op2.status_code == 201
        assert client.post(f"/api/reports/{report_id}/operations", json=first).json()["id"] == op1.json()["id"]
        changed_retry = dict(first, amount_kopecks=200_000)
        assert client.post(f"/api/reports/{report_id}/operations", json=changed_retry).status_code == 409
        assert client.get(f"/api/reports/{report_id}?account_id=darashina").status_code == 404
        detail = client.get(f"/api/reports/{report_id}?account_id=zhelezoglo").json()
        assert len(detail["operations"]) == 2
        assert client.get(f"/api/reports/{report_id}/operations?account_id=darashina").status_code == 404
        summary = client.get("/api/report-summary?account_id=zhelezoglo&date_from=2026-12-03&date_to=2026-12-04").json()
        assert summary["returns"]["in_lk"] == {"count": 1, "amount_kopecks": 100_000}
        assert summary["returns"]["outside_lk"] == {"count": 1, "amount_kopecks": 250_000}

        patched = client.patch(f"/api/reports/{report_id}/operations/{op2.json()['id']}", json={
            "account_id": "zhelezoglo", "amount_kopecks": 300_000,
        })
        assert patched.status_code == 200 and patched.json()["amount_kopecks"] == 300_000
        history = client.get(f"/api/reports/{report_id}/history?account_id=zhelezoglo").json()["history"]
        assert any(row["event"] == "operation_edited" and
                   row["changes"]["amount_kopecks"] == {"before": 250_000, "after": 300_000} for row in history)
        assert "+70000000000" not in str(history)
        assert client.get(f"/api/reports/{report_id}/history?account_id=darashina").status_code == 404
        assert client.post(f"/api/reports/{report_id}/operations/{op1.json()['id']}/void",
                           json={"account_id": "zhelezoglo"}).status_code == 200
        summary = client.get("/api/report-summary?account_id=zhelezoglo").json()
        assert summary["returns"]["in_lk"]["count"] == 0
        assert summary["returns"]["outside_lk"]["amount_kopecks"] == 300_000
        with Session(engine) as db:
            assert len(db.scalars(select(ManagerReportOperation)).all()) == 2
    finally:
        _close(engine)


def test_actual_product_expenses_match_analytics_and_period_without_adding_returns(monkeypatch, sign_in_pilot):
    engine, client = _client()
    app.dependency_overrides[get_export_db] = app.dependency_overrides[get_report_db]
    account = {"account_id": "zhelezoglo"}
    try:
        form = client.get("/").text
        report_id = client.post("/api/chats/1/reports", json=account).json()["id"]
        path = f"/api/reports/{report_id}"
        client.patch(path, json={**account, "employee_name": "Анна", "nm_id": None}).raise_for_status()
        expenses = (
            ("write_off", "Списание", 100_01), ("reverse_logistics", "Обратная логистика", 40_07),
            ("replacement", "Замена товара", 800_50),
        )
        for code, label, amount in expenses:
            assert f'<option value="{code}">{label}</option>' in form
            body = {**account, "client_key": f"expense-{code}", "operation_type": code,
                    "operation_date": "2026-12-03", "amount_kopecks": amount}
            assert client.post(f"{path}/operations", json=body).status_code == 422
            body["purpose"] = "Закрытие обращения"
            assert client.post(f"{path}/operations", json={**body, "amount_kopecks": 0}).status_code == 422
            created = client.post(f"{path}/operations", json=body)
            assert created.status_code == 201 and created.json()["operation_type"] == code
            assert client.post(f"{path}/operations", json=body).json()["id"] == created.json()["id"]
        matching = {**account, "date_from": "2026-12-03", "date_to": "2026-12-03"}
        total = sum(amount for _, _, amount in expenses)
        summary = client.get("/api/report-summary", params=matching).json()
        for code, _, amount in expenses:
            assert summary["returns"][code] == {"count": 1, "amount_kopecks": amount}
        assert summary["operation_count"] == 3 and summary["operation_amount_kopecks"] == total
        staff, = summary["employees"]
        assert staff["operation_count"] == 3 and staff["reported_amount_kopecks"] == total
        assert staff["returns_with_amount"] == staff["returns_in_lk"] == staff["returns_outside_lk"] == 0
        product, = summary["products"]
        assert product["nm_id"] == "123" and product["reported_amount_kopecks"] == total
        assert product["operation_count"] == 3 and product["reported_returns"] == 0
        period = client.get("/api/report-period", params={**matching, "period": "custom", "article": "123"}).json()
        assert period["totals"]["operations"] == 3 and period["totals"]["amount_kopecks"] == total
        assert client.get("/api/report-export.xlsx", params=matching).status_code == 401
        sessions = sessionmaker(engine)
        monkeypatch.setattr("app.main.auth_session_factory", sessions)
        monkeypatch.setitem(app.dependency_overrides, get_db, app.dependency_overrides[get_report_db])
        sign_in_pilot(client, sessions, "owner")
        export = client.get("/api/report-export.xlsx", params=matching)
        export.raise_for_status()
        with ZipFile(BytesIO(export.content)) as archive:
            sheet = archive.read("xl/worksheets/sheet2.xml").decode("utf-8")
            for _, label, _ in expenses:
                assert label in sheet
            assert "Закрытие обращения" not in sheet

        updated_id = created.json()["id"]
        changed = client.patch(f"{path}/operations/{updated_id}", json={**account, "operation_type": "write_off"})
        assert changed.status_code == 200 and changed.json()["operation_type"] == "write_off"
        assert client.post(f"{path}/operations/{updated_id}/void", json=account).status_code == 200
        summary = client.get("/api/report-summary", params=matching).json()
        assert summary["operation_count"] == 2 and summary["operation_amount_kopecks"] == total - expenses[-1][2]
    finally:
        app.dependency_overrides.pop(get_export_db, None)
        _close(engine)


def test_legacy_report_backfills_once_without_inventing_payment_date():
    engine, client = _client()
    try:
        with Session(engine) as db:
            db.add(ManagerReport(account_id="zhelezoglo", chat_id=1, employee_name="Мария",
                                 report_date=date(2026, 12, 1), status="complete",
                                 return_channel="outside_lk", return_phone="+70000000000",
                                 amount_kopecks=150_000))
            db.commit()
            report_id = db.scalar(select(ManagerReport.id))
            assert backfill_report_history(db) == (1, 1)
            db.commit()
            assert backfill_report_history(db) == (0, 0)
            db.commit()
            assert len(db.scalars(select(ManagerReportRevision)).all()) == 2
        detail = client.get(f"/api/reports/{report_id}?account_id=zhelezoglo").json()
        assert len(detail["operations"]) == 1
        assert detail["operations"][0]["operation_date"] is None
        assert detail["operations"][0]["date_source"] == "unknown_legacy"
        assert client.get("/api/report-summary?account_id=zhelezoglo").json()["returns"]["outside_lk"]["amount_kopecks"] == 150_000
        assert client.get("/api/report-summary?account_id=zhelezoglo&date_from=2026-12-01&date_to=2026-12-01").json()["returns"]["outside_lk"]["count"] == 0
        assert client.patch(f"/api/reports/{report_id}", json={
            "account_id": "zhelezoglo", "comment": "Исправили текст",
        }).status_code == 200
        assert client.patch(f"/api/reports/{report_id}", json={
            "account_id": "zhelezoglo", "amount_kopecks": 200_000,
        }).status_code == 200
        detail = client.get(f"/api/reports/{report_id}?account_id=zhelezoglo").json()
        assert len(detail["operations"]) == 1
        assert detail["operations"][0]["amount_kopecks"] == 200_000
        with Session(engine) as db:
            assert len(db.scalars(select(ManagerReportOperation)).all()) == 1
    finally:
        _close(engine)


def test_report_status_save_does_not_overwrite_corrected_legacy_operation():
    engine, client = _client()
    try:
        report_id = client.post("/api/chats/1/reports", json={"account_id": "zhelezoglo"}).json()["id"]
        first_save = client.patch(f"/api/reports/{report_id}", json={
            "account_id": "zhelezoglo", "employee_name": "Мария", "status": "complete",
            "return_channel": "in_lk", "return_request_number": "claim-1",
            "amount_kopecks": 100_000,
        })
        assert first_save.status_code == 200
        operation = first_save.json()["operations"][0]
        correction = client.patch(f"/api/reports/{report_id}/operations/{operation['id']}", json={
            "account_id": "zhelezoglo", "amount_kopecks": 200_000,
        })
        assert correction.status_code == 200
        for status in ("complete", "draft", "complete"):
            saved = client.patch(f"/api/reports/{report_id}", json={
                "account_id": "zhelezoglo", "status": status,
            })
            assert saved.status_code == 200
            assert saved.json()["operations"][0]["amount_kopecks"] == 200_000
    finally:
        _close(engine)
