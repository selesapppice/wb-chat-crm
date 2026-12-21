from datetime import date
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.main import app, get_db
from app.models import Account, Chat, ManagerReport, ManagerReportOperation
from app.report_export import get_export_db
from app.xlsx_export import Column, Sheet, make_xlsx


SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def _sheet_texts(archive: ZipFile, index: int) -> list[str]:
    root = ET.fromstring(archive.read(f"xl/worksheets/sheet{index}.xml"))
    return [item.text or "" for item in root.iter(f"{{{SHEET_NS}}}t")]


def test_xlsx_writer_keeps_user_text_literal_and_valid_xml():
    payload = make_xlsx((Sheet("Тест", (Column("Текст"),), (("=2+2",),), "Примечание", "Фильтр"),))
    with ZipFile(BytesIO(payload)) as archive:
        assert archive.testzip() is None
        for name in archive.namelist():
            if name.endswith(".xml"):
                ET.fromstring(archive.read(name))
        xml = archive.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert "'=2+2" in _sheet_texts(archive, 1)
        assert "<f>" not in xml


def test_report_export_scopes_cabinet_and_period_without_contacts(monkeypatch, sign_in_pilot):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([
            Account(id="zhelezoglo", name="ИП Тестовый", token_env="Z", enabled=True),
            Account(id="darashina", name="ИП Демо", token_env="D", enabled=True),
            Chat(id=1, account_id="zhelezoglo", wb_chat_id="z1", article="123", product="Товар Z",
                 buyer_name="PRIVATE BUYER Z"),
            Chat(id=2, account_id="darashina", wb_chat_id="d1", article="456", product="Товар D",
                 buyer_name="PRIVATE BUYER D"),
        ])
        db.flush()
        db.add_all([
            ManagerReport(id=1, account_id="zhelezoglo", chat_id=1, employee_name="Мария",
                          report_date=date(2026, 12, 4), nm_id="123", product_name="Товар Z",
                          status="complete", return_phone="PRIVATE PHONE Z", comment="PRIVATE COMMENT Z"),
            ManagerReport(id=2, account_id="darashina", chat_id=2, employee_name="Анна",
                          report_date=date(2026, 12, 4), nm_id="456", product_name="Товар D",
                          status="complete", return_phone="PRIVATE PHONE D", comment="PRIVATE COMMENT D"),
        ])
        db.flush()
        db.add_all([
            ManagerReportOperation(report_id=1, account_id="zhelezoglo", client_key="z1",
                                   operation_date=date(2026, 12, 4), operation_type="in_lk",
                                   amount_kopecks=150000, return_phone="PRIVATE OP PHONE Z"),
            ManagerReportOperation(report_id=1, account_id="zhelezoglo", client_key="legacy",
                                   operation_date=None, operation_type="outside_lk", amount_kopecks=25000,
                                   source="legacy_report"),
            ManagerReportOperation(report_id=2, account_id="darashina", client_key="d1",
                                   operation_date=date(2026, 12, 4), operation_type="in_lk",
                                   amount_kopecks=200000),
        ])
        db.commit()

    def test_db():
        with Session(engine) as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_export_db, test_db)
    monkeypatch.setitem(app.dependency_overrides, get_db, test_db)
    sessions = sessionmaker(engine)
    monkeypatch.setattr("app.main.auth_session_factory", sessions)
    client = TestClient(app, base_url="http://127.0.0.1:8810")
    try:
        # Even a manager with the export permission cannot open owner-only history.
        sign_in_pilot(client, sessions, "manager")
        assert client.get("/api/reports?account_id=zhelezoglo").status_code == 403
        assert client.get("/api/report-export.xlsx?account_id=zhelezoglo").status_code == 403
        sign_in_pilot(client, sessions, "owner")
        response = client.get("/api/report-export.xlsx", params={
            "account_id": "zhelezoglo", "employee": "Мария", "status": "complete",
            "date_from": "2026-12-04", "date_to": "2026-12-04",
        })
        assert response.status_code == 200
        assert response.headers["content-type"].startswith(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        assert response.headers["cache-control"].startswith("no-store")
        with ZipFile(BytesIO(response.content)) as archive:
            assert archive.testzip() is None
            names = archive.namelist()
            assert "xl/worksheets/sheet1.xml" in names and "xl/worksheets/sheet2.xml" in names
            report_text = " ".join(_sheet_texts(archive, 1))
            operation_text = " ".join(_sheet_texts(archive, 2))
            assert "ИП Тестовый" in report_text and "Товар Z" in report_text
            assert "ИП Демо" not in report_text and "Товар D" not in report_text
            assert "Возврат через ЛК" in operation_text
            assert "Дата неизвестна" not in operation_text
            assert "ИП Демо" not in operation_text
            operation_xml = archive.read("xl/worksheets/sheet2.xml").decode("utf-8")
            assert "1500.00" in operation_xml
            all_xml = " ".join(archive.read(name).decode("utf-8") for name in names if name.endswith(".xml"))
            for secret in ("PRIVATE BUYER", "PRIVATE PHONE", "PRIVATE COMMENT", "PRIVATE OP PHONE"):
                assert secret not in all_xml
        all_time = client.get("/api/report-export.xlsx?account_id=zhelezoglo")
        with ZipFile(BytesIO(all_time.content)) as archive:
            assert "Дата неизвестна" in " ".join(_sheet_texts(archive, 2))
        assert client.get("/api/report-export.xlsx?account_id=unknown").status_code == 404
        assert client.get("/api/report-export.xlsx?date_from=2026-12-05&date_to=2026-12-04").status_code == 422
    finally:
        app.dependency_overrides.pop(get_export_db, None)
        engine.dispose()
