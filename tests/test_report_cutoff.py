"""Only synthetic data from one cabinet. No HTTP or workbook files on disk."""
import json
import os
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.database import Base
from app.models import (Account, Chat, ManagerReport, ManagerReportOperation,
                        ManagerReportRevision, ReviewSnapshot, User)
from app.report_export import report_excel
from app.report_filters import ReportFilters
from app.report_periods import Period, _rollup, period_excel
from app.reporting import report_summary
from app.user_auth import Principal
from app.access_control import PRESETS


A = "zhelezoglo"
FIRST = date(2026, 12, 5)
NEXT = FIRST + timedelta(days=1)
MIDNIGHT = datetime(2026, 12, 5, 21, tzinfo=timezone.utc)
NAMES = {1: "Автор", 2: "Новый сотрудник"}


def sheet(blob, index):
    with ZipFile(BytesIO(blob)) as book:
        assert book.testzip() is None
        doc = ElementTree.fromstring(book.read(f"xl/worksheets/sheet{index}.xml"))
    rows = [
        {cell.get("r").rstrip("0123456789"): "".join(cell.itertext()) for cell in row}
        for row in doc.findall(".//{*}row") if int(row.get("r")) >= 4]
    return [{key: data.get(col, "") for col, key in rows[0].items()} for data in rows[1:]]


@pytest.fixture
def pilot():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id=A, name="Тестовый", token_env="TEST"))
        for uid, name in NAMES.items():
            db.add(User(id=uid, login=str(uid), display_name=name,
                        role="employee", password_hash="-", password_salt="-"))
        db.flush()
        db.add(Chat(id=1, account_id=A, wb_chat_id="test", article="100"))
        db.add(ReviewSnapshot(account_id=A, feedback_id="abc", rating=2,
                              review_created_at=MIDNIGHT - timedelta(hours=1)))
        db.flush()
        db.add(ManagerReport(id=1, chat_id=1, account_id=A, report_date=FIRST, author_user_id=1,
                             employee_name="Автор", status="complete", review_feedback_id="abc",
                             negative_result="supplemented", created_at=MIDNIGHT - timedelta(minutes=10)))
        db.flush()
        db.add(ManagerReportOperation(id=1, account_id=A, report_id=1, client_key="fixture",
                                      operation_type="outside_lk", operation_date=NEXT, amount_kopecks=10000))
        db.flush()
        def revision(event, seconds, actor, op=None, **changes):
            db.add(ManagerReportRevision(report_id=1, account_id=A, actor_user_id=actor,
                    operation_id=op, event=event, created_at=MIDNIGHT + timedelta(seconds=seconds),
                    changes_json=json.dumps({k: {"after": v} for k, v in changes.items()})))
        revision("report_created", -600, 1, status="draft", report_date=FIRST.isoformat())
        revision("report_edited", 0, 2, status="complete", review_feedback_id="abc", negative_result="supplemented")
        revision("operation_created", 5, 1, 1, operation_type="outside_lk")
        revision("operation_edited", 7, 2, 1, amount_kopecks=10000)
        revision("report_follow_up_completed", 9, 1, pending=False)
        db.commit()
        request = Request({"type": "http", "scheme": "http", "path": "/", "server": ("testserver", 80),
                           "headers": [(b"host", b"testserver")]})
        request.state.auth_user = Principal(1, "owner", "Руководитель", "manager", permissions=PRESETS["manager"],
                                            is_owner=True, owner_factor=True)
        yield db, request, revision
    engine.dispose()


def test_day_rollup_follows_history_without_moving_payments(pilot):
    db, request, revision = pilot
    day = Period(FIRST, FIRST, A, "", "")
    today = Period(NEXT, NEXT, A, "", "")
    old = _rollup(db, day, {A: A}, include_facts=True)
    assert old["totals"] == dict(reports=1, completed=0, drafts=1, operations=0, amount_kopecks=0,
                                 refund_amount_kopecks=0, expense_amount_kopecks=0)
    assert old["facts"][0]["employee_id"] == 1
    first = report_summary(db, A, FIRST, FIRST)
    assert (first["completed"], first["drafts"], first["unique_linked_reviews"]) == (0, 1, 0)
    assert first["work_in_period"] == {"completed_later": 0, "follow_ups": 0}
    later = _rollup(db, today, {A: A})
    assert later["totals"] == dict(reports=0, completed=0, drafts=0, operations=1, amount_kopecks=10000,
                                   refund_amount_kopecks=10000, expense_amount_kopecks=0)
    assert later["work_in_period"] == report_summary(db, A, NEXT, NEXT)["work_in_period"] == {
        "completed_later": 1, "follow_ups": 1}
    assert _rollup(db, Period(NEXT, NEXT, A, "#2", "100"), {A:A})["work_in_period"] == {
        "completed_later": 1, "follow_ups": 0}
    assert _rollup(db, Period(NEXT, NEXT, A, "", "101"), {A:A})["work_in_period"] == {
        "completed_later": 0, "follow_ups": 0}
    merged = report_summary(db, A, FIRST, NEXT)
    assert merged["completed"] == merged["operation_count"] == merged["unique_linked_reviews"] == 1
    assert next(e["employee_id"] for e in merged["employees"] if e["completed_reports"]) == 2
    assert next(e["employee_id"] for e in merged["employees"] if e["operation_count"]) == 1
    assert next(e["employee_id"] for e in merged["employees"] if e["review_results_with_id"]) == 2
    history = report_excel(request, db, ReportFilters(account_id=A, date_from=FIRST, date_to=FIRST))
    row, = sheet(history.body, 1)
    assert row["Статус"] == "Завершён" and row["Статус для сводки"] == "Черновик"
    assert not row["Исполнитель по чату"] and not row["Исход для сводки"]
    assert sheet(period_excel(request, db, day).body, 1)[0]["Черновики"] == "1"
    actual = period_excel(request, db, today)
    assert sheet(actual.body, 1)[0]["Сумма операций, ₽"] == "100.00"
    assert [row["Сотрудник"] for row in sheet(actual.body, 6)] == [NAMES[2], NAMES[1]]
    assert sheet(actual.body, 6)[0]["Время действия, МСК"] == "06.12.2026 00:00:00"
    revision("report_edited", 86401, 1, status="draft")
    db.get(ManagerReport, 1).status = "draft"
    db.commit()
    assert report_summary(db, A, FIRST, NEXT)["completed"] == 1
    assert report_summary(db, A)["completed"] == 0
    historic = report_excel(request, db, ReportFilters(account_id=A, date_from=FIRST, date_to=NEXT))
    row, = sheet(historic.body, 1)
    assert row["Статус"] == "Черновик" and row["Статус для сводки"] == "Завершён"
    assert row["Исполнитель по чату"] == NAMES[2] and row["Исполнитель по отзыву"] == NAMES[2]


def test_previous_work_panel_uses_period_actions_without_extra_expenses(pilot):
    pw = pytest.importorskip("playwright.sync_api")
    db, _, _ = pilot
    payload = _rollup(db, Period(NEXT, NEXT, A, "", ""), {A: A})
    static = Path(__file__).resolve().parents[1] / "app" / "static"
    with pw.sync_playwright() as runner:
        browser = runner.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        page = browser.new_page()
        page.route("**/*", lambda route: route.abort())
        page.set_content('<main id="content"></main><p id="sourceNote"></p>')
        page.add_script_tag(path=str(static / "range-picker.js"))
        page.add_script_tag(path=str(static / "report-workspace.js"))
        page.add_style_tag(path=str(static / "report-workspace.css"))
        page.evaluate("""payload => WbReportWorkspace.render({
            state:{request:1,reportView:'summary',reportSummaryAccount:'zhelezoglo',reportPeriod:'day',
                   reportSummaryEmployee:'',reportSummaryArticle:'',reportAnchor:'2026-12-06'},
            request:1, getJson:async()=>payload, accountName:()=> 'Тестовый', rerender:()=>{}
        })""", json.loads(json.dumps(payload, default=str)))
        assert page.locator(".report-prior-work dd").all_text_contents() == ["1", "1"]
        assert page.locator(".report-summary-metric strong").all_text_contents()[:4] == ["0", "0", "0", "1"]
        browser.close()


def test_later_correction_does_not_reclassify_the_day_of_a_past_action(pilot):
    db, _, revision = pilot
    revision("report_edited", 86401, 2, report_date=NEXT.isoformat())
    db.get(ManagerReport, 1).report_date = NEXT
    db.commit()
    assert report_summary(db, A, NEXT, NEXT)["work_in_period"] == {"completed_later": 1, "follow_ups": 1}
    assert report_summary(db, A)["work_in_period"] == {"completed_later": 1, "follow_ups": 1}
