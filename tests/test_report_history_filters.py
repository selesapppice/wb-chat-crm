"""REP-07/09: report history and its Excel export share one filtered cohort."""

import json
from datetime import date, datetime, timezone
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.database import Base
from app.main import app, get_db
from app.models import (Account, Chat, ManagerReport, ManagerReportOperation,
                        NegativeReviewClassification, OrderSnapshot, ReturnSnapshot,
                        ReviewSnapshot)
from app.report_export import get_export_db
from app.reporting import get_report_db


NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def _sheet_ids(payload: bytes, sheet_number: int) -> set[int]:
    with ZipFile(BytesIO(payload)) as archive:
        root = ET.fromstring(archive.read(f"xl/worksheets/sheet{sheet_number}.xml"))
    result = set()
    for row in root.iter(f"{NS}row"):
        if int(row.attrib["r"]) < 5:
            continue
        first = row.find(f"{NS}c")
        assert first is not None and first.attrib["r"].startswith("A")
        value = first.find(f"{NS}is/{NS}t")
        assert value is not None and value.text
        result.add(int(value.text))
    return result


def _sign_in_owner(client, engine, monkeypatch, sign_in_pilot):
    sessions = sessionmaker(engine)
    monkeypatch.setattr("app.main.auth_session_factory", sessions)
    monkeypatch.setitem(app.dependency_overrides, get_db, app.dependency_overrides[get_report_db])
    sign_in_pilot(client, sessions, "owner")


def test_report_history_filters_pages_and_export_match(tmp_path, monkeypatch, sign_in_pilot):
    engine = create_engine(f"sqlite:///{tmp_path / 'history.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    # Each row changes one predicate of the combined query. 8 belongs to the
    # other cabinet; 7 has a later report date but an operation inside the period.
    rows = [
        # id, cabinet, article, category, reason, result, employee, buyer, report date
        (1, "zhelezoglo", "101", "Кухня", "defect", "deleted", "Мария", "Ольга Орлова", 4),
        (2, "zhelezoglo", "101", "Кухня", "packaging", "supplemented", "Мария", "Надежда", 4),
        (3, "zhelezoglo", "202", "Кухня", "defect", "generated", "Анна", "Ольга Иванова", 4),
        (4, "zhelezoglo", "101", "Кухня", "defect", "deleted", "Анна", "Ольга Соколова", 4),
        (5, "zhelezoglo", "101", "Кухня", "defect", "deleted", "Мария", "Татьяна", 4),
        (6, "zhelezoglo", "101", "Кухня", "defect", "deleted", "Мария", "Ольга Петрова", 4),
        (7, "zhelezoglo", "101", "Кухня", "defect", "deleted", "Мария", "Ольга Пример", 5),
        (8, "darashina", "101", "Кухня", "defect", "deleted", "Мария", "Ольга Другая", 4),
        (9, "zhelezoglo", "101", "Электроника", "defect", "deleted", "Мария", "Ольга Светлова", 4),
    ]
    with Session(engine) as db:
        db.add_all([
            Account(id="zhelezoglo", name="Тестовый", token_env="TEST_Z"),
            Account(id="darashina", name="Демо", token_env="TEST_D"),
        ])
        for rid, cabinet, article, category, reason, result, employee, buyer, day in rows:
            feedback_id = f"review-{rid}"
            raw = ({"_f12_observation": {"source": "seller_internal_fetch",
                                          "productInfo": {"category": category}}} if rid == 1
                   else {"productInfo": {"category": category}})
            db.add(Chat(id=rid, account_id=cabinet, wb_chat_id=f"chat-{rid}",
                        article=article, product=f"Товар {rid}", buyer_name=buyer))
            db.add(ReviewSnapshot(account_id=cabinet, feedback_id=feedback_id, nm_id=article, rating=2,
                                  raw_json=json.dumps(raw, ensure_ascii=False)))
            db.add(NegativeReviewClassification(account_id=cabinet, feedback_id=feedback_id,
                                                reason_codes_json=json.dumps([reason]),
                                                primary_reason_code=reason))
            db.add(ManagerReport(id=rid, account_id=cabinet, chat_id=rid, nm_id=article,
                                 product_name=f"Товар {rid}", employee_name=employee,
                                 report_date=date(2026, 12, day), negative_result=result,
                                 review_feedback_id=feedback_id,
                                 status="draft" if rid == 3 else "complete"))
        # A voided operation does not turn report 2 into an expense. Report 6
        # has a real legacy expense with unknown date. Report 3's operation is
        # outside the export period, while report 7's operation is inside it.
        for rid, op_date, voided, source in [
            (1, date(2026, 12, 4), False, "manual"),
            (2, date(2026, 12, 4), True, "manual"),
            (3, date(2026, 12, 2), False, "manual"),
            (5, date(2026, 12, 4), False, "manual"),
            (6, None, False, "legacy_report"),
            (7, date(2026, 12, 4), False, "manual"),
            (8, date(2026, 12, 4), False, "manual"),
            (9, date(2026, 12, 4), False, "manual"),
        ]:
            db.add(ManagerReportOperation(id=rid, report_id=rid,
                                          account_id="darashina" if rid == 8 else "zhelezoglo",
                                          client_key=f"op-{rid}", operation_date=op_date,
                                          operation_type="in_lk", amount_kopecks=100_000,
                                          source=source,
                                          voided_at=datetime(2026, 12, 4, tzinfo=timezone.utc) if voided else None))
        db.commit()

    def test_db():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_report_db] = test_db
    app.dependency_overrides[get_export_db] = test_db
    client = TestClient(app, base_url="http://127.0.0.1:8810")
    try:
        _sign_in_owner(client, engine, monkeypatch, sign_in_pilot)
        def ids(**params):
            response = client.get("/api/reports", params={"account_id": "zhelezoglo", **params})
            assert response.status_code == 200, response.text
            data = response.json()
            return {item["id"] for item in data["reports"]}, data

        assert ids(article="101")[0] == {1, 2, 4, 5, 6, 7, 9}
        assert ids(category="Кухня")[0] == {1, 2, 3, 4, 5, 6, 7}
        assert ids(reason="packaging")[0] == {2}
        assert ids(result="generated")[0] == {3}
        assert ids(expenses="no")[0] == {2, 4}
        assert ids(expenses="yes")[0] == {1, 3, 5, 6, 7, 9}
        assert ids(employee="Анна")[0] == {3, 4}
        assert ids(q="Татьяна")[0] == {5}

        combined = {"account_id": "zhelezoglo", "article": "101", "category": "Кухня",
                    "reason": "defect", "result": "deleted", "expenses": "yes",
                    "employee": "Мария", "q": "Ольга", "status": "complete",
                    "date_from": "2026-12-04", "date_to": "2026-12-04"}
        pages = []
        for number in (1, 2, 3):
            response = client.get("/api/reports", params={**combined, "page": number, "page_size": 1})
            assert response.status_code == 200, response.text
            data = response.json()
            assert data["page"] == number and data["page_size"] == 1 and data["total"] == 2
            assert data["has_more"] is (number < 2)
            pages.extend(row["id"] for row in data["reports"])
        assert set(pages) == {1, 6} and len(pages) == 2

        export = client.get("/api/report-export.xlsx", params={**combined, "page": 2, "page_size": 1})
        assert export.status_code == 200, export.text
        assert _sheet_ids(export.content, 1) == set(pages)
        # Operations use their own dates: 7 qualifies despite its report date
        # being outside the period, while 6 has no operation date.
        assert _sheet_ids(export.content, 2) == {1, 7}

        period_export = client.get("/api/report-export.xlsx", params={
            "account_id": "zhelezoglo", "date_from": "2026-12-04", "date_to": "2026-12-04",
        })
        assert period_export.status_code == 200, period_export.text
        assert _sheet_ids(period_export.content, 1) == {1, 2, 3, 4, 5, 6, 9}
        assert _sheet_ids(period_export.content, 2) == {1, 2, 5, 7, 9}
    finally:
        app.dependency_overrides.pop(get_report_db, None)
        app.dependency_overrides.pop(get_export_db, None)
        engine.dispose()


def test_large_history_and_exact_return_or_secondary_reason(tmp_path, two_synthetic_accounts, monkeypatch, sign_in_pilot):
    engine = create_engine(f"sqlite:///{tmp_path / 'large-history.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([
            Account(id="zhelezoglo", name="Тестовый", token_env="TEST_Z"),
            Account(id="darashina", name="Демо", token_env="TEST_D"),
        ])
        for rid in range(1, 307):
            cabinet = "darashina" if rid == 306 else "zhelezoglo"
            db.add(Chat(id=rid, account_id=cabinet, wb_chat_id=f"chat-{cabinet}-{rid}", article="101"))
            db.add(ManagerReport(id=rid, account_id=cabinet, chat_id=rid, nm_id="101",
                                 report_date=date(2026, 12, 4), status="complete",
                                 return_request_number="claim-shared" if rid in (1, 306) else None,
                                 review_feedback_id="shared-feedback" if rid in (3, 306) else None))
        db.add_all([
            OrderSnapshot(account_id="zhelezoglo", chat_id=2, rid="shared-rid"),
            OrderSnapshot(account_id="darashina", chat_id=306, rid="shared-rid"),
            ReturnSnapshot(account_id="zhelezoglo", request_number="claim-shared",
                           raw_json='{"userReasonID":42}'),
            ReturnSnapshot(account_id="darashina", request_number="claim-shared",
                           raw_json='{"userReasonID":42}'),
            ReturnSnapshot(account_id="zhelezoglo", request_number="claim-by-rid", rid="shared-rid",
                           raw_json='{"userReasonID":43}'),
            ReturnSnapshot(account_id="darashina", request_number="other-claim-by-rid", rid="shared-rid",
                           raw_json='{"userReasonID":99}'),
            ReviewSnapshot(account_id="zhelezoglo", feedback_id="shared-feedback", rating=2),
            ReviewSnapshot(account_id="darashina", feedback_id="shared-feedback", rating=2),
            NegativeReviewClassification(account_id="zhelezoglo", feedback_id="shared-feedback",
                                         reason_codes_json='["first","secondary"]', primary_reason_code="first"),
            NegativeReviewClassification(account_id="darashina", feedback_id="shared-feedback",
                                         reason_codes_json='["first","other"]', primary_reason_code="first"),
        ])
        db.commit()

    def test_db():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_report_db] = test_db
    app.dependency_overrides[get_export_db] = test_db
    client = TestClient(app, base_url="http://127.0.0.1:8810")
    try:
        _sign_in_owner(client, engine, monkeypatch, sign_in_pilot)
        page1 = client.get("/api/reports", params={"account_id": "zhelezoglo", "page": 1,
                                                    "page_size": 300}).json()
        page2 = client.get("/api/reports", params={"account_id": "zhelezoglo", "page": 2,
                                                    "page_size": 300}).json()
        assert page1["total"] == page2["total"] == 305
        assert len(page1["reports"]) == 300 and page1["has_more"] is True
        assert len(page2["reports"]) == 5 and page2["has_more"] is False
        assert {row["id"] for row in page1["reports"] + page2["reports"]} == set(range(1, 306))
        large_export = client.get("/api/report-export.xlsx", params={"account_id": "zhelezoglo"})
        assert large_export.status_code == 200
        assert _sheet_ids(large_export.content, 1) == set(range(1, 306))

        def by_reason(cabinet, reason):
            response = client.get("/api/reports", params={"account_id": cabinet,
                                                          "article": "101", "reason": reason})
            assert response.status_code == 200, response.text
            return {row["id"] for row in response.json()["reports"]}

        assert by_reason("zhelezoglo", "42") == {1}  # Exact request number.
        assert by_reason("zhelezoglo", "43") == {2}  # Exact RID through order.
        assert by_reason("zhelezoglo", "secondary") == {3}  # Non-primary classified code.
        assert by_reason("darashina", "43") == set()  # Same RID, different cabinet and reason.
        assert by_reason("darashina", "secondary") == set()  # Same review ID, different cabinet.
    finally:
        app.dependency_overrides.pop(get_report_db, None)
        app.dependency_overrides.pop(get_export_db, None)
        engine.dispose()
