"""Offline manager export with the production filters and synthetic local accounts."""

from datetime import date
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile
import sqlite3

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import finance_export, main
from app.database import Base
from app.models import Account, Chat, ManagerReport, ManagerReportOperation
from app.models import SalesReportOperation
from app.reporting import get_report_db
from app.xlsx_export import NS


URL = "/api/analytics/finance.xlsx"
DAY = date(2026, 12, 4)


@pytest.fixture
def local(monkeypatch, two_synthetic_accounts):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as db:
        for number, key in enumerate(("zhelezoglo", "darashina"), 1):
            db.add(Account(id=key, name=f"Кабинет {number}", token_env="TEST"))
            db.add(Chat(id=number, wb_chat_id="same", account_id=key, article="123", buyer_name="PRIVATE buyer"))
            db.add(ManagerReport(id=number, account_id=key, chat_id=number, nm_id="123", report_date=DAY,
                                 product_name="Товар", comment="PRIVATE comment", status="complete"))
        db.flush()
        for index in range(23):
            db.add(ManagerReportOperation(report_id=1, account_id="zhelezoglo", client_key=f"return-{index}",
                                          operation_type="in_lk", operation_date=DAY, amount_kopecks=1000,
                                          return_request_number=f"claim-{index}", return_phone="PRIVATE phone"))
        for key, report, day, code, amount in (
            ("zhelezoglo", 1, DAY, "write_off", 375),
            ("zhelezoglo", 1, date(2026, 12, 3), "in_lk", 4433),
            ("darashina", 2, DAY, "in_lk", 9988),
        ):
            db.add(ManagerReportOperation(report_id=report, account_id=key, client_key=f"extra-{amount}",
                                          operation_type=code, operation_date=day, amount_kopecks=amount,
                                          purpose="PRIVATE purpose"))

    def test_db():
        with sessions() as db:
            yield db

    monkeypatch.setattr(main, "auth_session_factory", sessions)
    monkeypatch.setattr(main.app, "dependency_overrides", {**main.app.dependency_overrides,
                                                           main.get_db: test_db, get_report_db: test_db})
    client = TestClient(main.app, base_url="http://127.0.0.1:8812")
    try:
        yield client, sessions
    finally:
        client.close()
        engine.dispose()


def sheet(book, index):
    root = ET.fromstring(book.read(f"xl/worksheets/sheet{index}.xml"))
    assert root.find(f".//{{{NS}}}f") is None
    return {cell.attrib["r"]: "".join(cell.itertext()) for cell in root.iter(f"{{{NS}}}c")}


def test_large_sales_export_preserves_numeric_amounts_and_currencies(local, sign_in_pilot):
    client, sessions = local
    sign_in_pilot(client, sessions, "manager")
    with sessions.begin() as db:
        db.add_all(SalesReportOperation(account_id="zhelezoglo", report_id="77", rrd_id=str(i+1), rid=f"return-{i}",
                                       nm_id="123", operation="return", event_date=DAY,
                                       amount="1.25", currency="RUB" if i % 2 else "BYN")
                   for i in range(600))
        db.connection().connection.driver_connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
    response = client.get(URL, params={"account_id": "zhelezoglo", "group": "wb_sales"})
    assert response.status_code == 200
    with ZipFile(BytesIO(response.content)) as book:
        rows = sheet(book, 4)
        assert len([key for key in rows if key.startswith("E") and int(key[1:]) >= 5]) == 600
        for index, column in ((4, "E"), (5, "B")):
            xml = ET.fromstring(book.read(f"xl/worksheets/sheet{index}.xml"))
            amounts = [c for c in xml.iter(f"{{{NS}}}c") if c.attrib["r"].startswith(column)
                       and int(c.attrib["r"][1:]) >= 5]
            assert all(c.get("t") != "inlineStr" and c.find(f"{{{NS}}}v") is not None for c in amounts)
        totals = sheet(book, 5)
        assert (totals["A5"], totals["B5"], totals["A6"], totals["B6"]) == ("BYN", "375.00", "RUB", "375.00")


def test_manager_exports_all_matching_rows_and_unfiltered_summary(local, sign_in_pilot):
    client, sessions = local
    sign_in_pilot(client, sessions, "manager")
    params = {"account_id": "zhelezoglo", "period": "day", "anchor": DAY.isoformat(),
              "group": "returns", "operation_type": "in_lk", "article": "123", "page": 2, "page_size": 2}
    response = client.get(URL, params=params)
    assert response.status_code == 200, response.text[:200]
    assert response.headers["cache-control"].startswith("no-store")
    assert response.headers["content-disposition"].startswith('attachment; filename="wb-crm-finance-')
    assert response.headers["content-type"].startswith("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    with ZipFile(BytesIO(response.content)) as book:
        assert book.testzip() is None
        summary, channels, products, operations = [sheet(book, i) for i in range(1, 5)]
        assert "Кабинет 1" in summary["A3"] and "04.12.2026" in summary["A3"] and "123" in summary["A3"]
        assert summary["B5"] == "24" and summary["C5"] == "233.75"
        assert summary["C6"] == "230.00" and summary["D6"] == "10.00"
        assert "3.75" in channels.values() and "233.75" in products.values()
        assert products["G5"] == "230.00" and products["I5"] == "3.75"
        assert {operations[f"H{n}"] for n in range(5, 28)} == {f"claim-{n}" for n in range(23)}
        assert "A28" not in operations
        assert operations["G5"] == "10.00" and operations["E5"] == str((DAY - date(1899, 12, 30)).days)
        text = " ".join(book.read(path).decode() for path in book.namelist() if path.endswith(".xml"))
        assert "PRIVATE" not in text and "Кабинет 2" not in text and "99.88" not in text and "44.33" not in text
    assert client.get(URL, params={**params, "account_id": "unknown"}).status_code == 404
    assert client.get(URL, params={"period": "custom", "date_from": "2026-12-05", "date_to": "2026-12-04"}).status_code == 422
    assert client.get(URL, params={"group": "unknown"}).status_code == 422


def test_wb_history_in_own_sheet_without_prices(local, sign_in_pilot):
    from datetime import datetime
    from app.models import ReturnHistorySnapshot
    client, sessions = local
    sign_in_pilot(client, sessions, "manager")
    with sessions.begin() as db:
        db.add(ReturnHistorySnapshot(account_id="zhelezoglo", sale_id="R-1234", rid="unique", nm_id="555",
                                     event_date=datetime(2026,12,4), amount=678.99, currency="RUB"))
    response = client.get(URL, params=dict(account_id="zhelezoglo", group="wb_history", article="555"))
    assert response.status_code == 200
    with ZipFile(BytesIO(response.content)) as book:
        products, history = sheet(book, 3), sheet(book, 4)
        assert products["J5"] == "1" and not products.get("I5") and not products.get("G5")
        assert history["C5"] == "R-1234" and "678.99" not in history.values()


def test_export_requires_manager_and_same_local_origin(local, sign_in_pilot):
    client, sessions = local
    assert client.get(URL).status_code == 401
    sign_in_pilot(client, sessions, "employee")
    assert client.get(URL).status_code == 403
    sign_in_pilot(client, sessions, "manager")
    assert client.get(URL, headers={"origin": "http://127.0.0.1:9000"}).status_code == 403
    assert client.get(URL, headers={"host": "outside.invalid"}).status_code == 403


def test_claims_are_not_payment_rows_and_partial_exports_fail_closed(local, sign_in_pilot, monkeypatch):
    client, sessions = local
    sign_in_pilot(client, sessions, "manager")
    real = finance_export.finance_analytics
    with sessions() as db:
        data = real(db, account_id="zhelezoglo", period="all", anchor=None, date_from=None, date_to=None,
                    operation_type="", article="", group="claims_without_payment", page=1, page_size=20,
                    export_all=True)
    data["items"] = [{"account_id": "zhelezoglo", "article": "123", "request_number": "=1+1",
                      "day": DAY.isoformat(), "issues": ["Нет связи"], "amount_kopecks": 999_999}]
    data["total"] = 1
    data["totals"]["claims_without_payment"] = 1
    monkeypatch.setattr(finance_export, "finance_analytics", lambda db, **kwargs: data)
    params = {"group": "claims_without_payment", "account_id": "zhelezoglo"}
    response = client.get(URL, params=params)
    assert response.status_code == 200
    with ZipFile(BytesIO(response.content)) as book:
        claims = sheet(book, 4)
        assert claims["A1"] == "Заявки" and "по дате заявки" in claims["A2"]
        assert claims["C5"] == "'=1+1" and "9999.99" not in claims.values()
    data["total"] = 100_001
    assert client.get(URL, params=params).status_code == 413
    data["total"] = 2
    assert client.get(URL, params=params).status_code == 409
