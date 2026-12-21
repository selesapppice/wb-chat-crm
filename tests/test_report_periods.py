from datetime import date, datetime
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import main
from app.database import Base
from app.models import Account, Chat, ManagerReport, ManagerReportOperation
from app.reporting import get_report_db


def test_periods_follow_each_fact_date_and_notes_do_not_duplicate_money(tmp_path, monkeypatch, two_synthetic_accounts,
                                                                        owner_step_ready):
    engine = create_engine("sqlite:///" + (tmp_path / "period.db").as_posix())
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(main, "auth_session_factory", factory)

    def database():
        with factory() as db:
            yield db

    with factory.begin() as db:
        for cabinet in ("zhelezoglo", "darashina"):
            db.add(Account(id=cabinet, name=cabinet, token_env="TEST"))
        db.flush()
        for key, cabinet in [(1, "zhelezoglo"), (2, "darashina"), (3, "zhelezoglo")]:
            db.add(Chat(id=key, wb_chat_id=str(key), account_id=cabinet, article="123"))
            db.flush()
            db.add(ManagerReport(id=key, chat_id=key, account_id=cabinet, employee_name="Ирина",
                                 status="complete" if key != 2 else "draft",
                                 report_date=date(2026, 12, 4 if key == 1 else 5)))
        db.flush()
        for key, day, value, void in [(1, 5, 12550, False), (2, 6, 300, False),
                                     (3, 5, 5000, True), (4, None, 200, False)]:
            db.add(ManagerReportOperation(report_id=1, account_id="zhelezoglo", client_key=str(key),
                                         operation_date=date(2026, 12, day) if day else None,
                                         operation_type="outside_lk", amount_kopecks=value,
                                         voided_at=datetime(2026, 12, 5) if void else None))
    main.app.dependency_overrides[get_report_db] = database
    main.app.dependency_overrides[main.get_db] = database
    try:
        client = TestClient(main.app)
        url = "/api/report-period"
        params = {"period": "day", "anchor": "2026-12-05", "article": "123", "employee": "Автор не установлен"}
        assert client.get(url, params={**params, "employee": "Ирина"}).json()["totals"]["reports"] == 0
        response = client.get(url, params=params)
        assert response.status_code == 200, response.text
        summary = response.json()
        assert summary["totals"] == {"reports": 2, "drafts": 1, "completed": 1,
                                     "operations": 1, "amount_kopecks": 12550,
                                     "refund_amount_kopecks": 12550, "expense_amount_kopecks": 0}
        assert summary["undated_operations"] == 1
        for name in ("by_account", "by_employee", "by_product", "by_day"):
            assert sum(row["amount_kopecks"] for row in summary[name]) == 12550
            assert sum(row["reports"] for row in summary[name]) == 2
        other = client.get(url, params={**params, "account_id": "darashina"}).json()
        assert other["totals"]["drafts"] == 1 and other["totals"]["operations"] == 0
        assert client.get(url, params={**params, "article": "missing"}).json()["totals"]["reports"] == 0
        week = client.get(url, params={**params, "period": "week"}).json()
        assert (week["date_from"], week["date_to"], week["totals"]["amount_kopecks"]) == ("2026-11-30", "2026-12-06", 12850)
        month = client.get(url, params={"period": "month", "anchor": "2024-02-02"}).json()
        assert month["date_to"] == "2024-02-29"
        assert client.get(url, params={"period": "custom", "date_from": "2026-12-06", "date_to": "2026-12-05"}).status_code == 422
        assert client.put(url + "/note", params=params, json={"text": "x", "version": 0}).status_code == 403
        setup = client.post("/api/auth/setup", json={"login": "manager", "display_name": "Ирина", "password": "test-manager-password"})
        assert setup.status_code in (200, 201), setup.text
        note = {"text": "Расход уточнён с коллегами", "version": 0}
        saved = client.put(url + "/note", params=params, json=note)
        assert saved.status_code == 200 and saved.json()["version"] == 1
        assert client.put(url + "/note", params=params, json=note).json()["version"] == 1
        assert client.put(url + "/note", params=params, json={"text": "Конфликт", "version": 0}).status_code == 409
        again = client.get(url, params=params).json()
        assert again["totals"] == summary["totals"] and again["notes"][0]["text"] == note["text"]
        assert not client.get(url, params={**params, "account_id": "darashina"}).json()["notes"]
        assert client.post("/api/auth/users", json={"login": "anna", "display_name": "Анна", "role": "employee", "permissions": ["reports", "reports.all"],
                                                    "password": "test-employee-password"}).status_code == 201
        colleague = TestClient(main.app)
        assert colleague.post("/api/auth/login", json={"login": "anna", "password": "test-employee-password"}).status_code == 200
        assert colleague.get(url, params=params).json()["my_note"] == {"text": "", "version": 0}
        assert colleague.put(url + "/note", params=params, json={"text": "Сверено", "version": 0}).status_code == 200
        combined = client.get(url, params=params).json()
        assert len(combined["notes"]) == 2 and combined["my_note"]["text"] == note["text"]
        assert combined["totals"] == summary["totals"]
        output = client.get(url + ".xlsx", params=params)
        assert output.status_code == 200
        with ZipFile(BytesIO(output.content)) as archive:
            sheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
            ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            assert sheet.find(".//s:c[@r='B5']/s:v", ns).text == "2"
            assert sheet.find(".//s:c[@r='F5']/s:v", ns).text == "125.50"
            assert note["text"].encode() not in archive.read("xl/worksheets/sheet1.xml")
            assert sheet.find(".//s:c[@r='G5']/s:v", ns).text == "125.50"
            assert sheet.find(".//s:c[@r='H5']/s:v", ns).text == "0.00"
            names = [s.get("name") for s in ET.fromstring(archive.read("xl/workbook.xml")).findall(".//s:sheet", ns)]
            notes = ET.fromstring(archive.read(f"xl/worksheets/sheet{names.index('Дополнения')+1}.xml"))
            assert {notes.find(f".//s:c[@r='C{n}']/s:is/s:t", ns).text for n in (5, 6)} == {note["text"], "Сверено"}
    finally:
        main.app.dependency_overrides.pop(get_report_db, None)
        main.app.dependency_overrides.pop(main.get_db, None)
        engine.dispose()
