"""Cross-check the same employee, report, review outcome and paid operation in all projections."""
import json
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.database import Base
from app.models import (Account, Chat, ManagerReport, ManagerReportOperation, ManagerReportRevision,
                        ReplyActionLog, ReviewRatingAssessment, ReviewSnapshot, User)
from app.report_export import report_excel
from app.report_filters import ReportFilters
from app.report_periods import Period, _rollup, period_excel
from app.reporting import report_summary
from app.staff_analytics import staff_metrics
from app.user_auth import Principal
from app.access_control import PRESETS


A, B = "zhelezoglo", "darashina"
DAY = date(2026, 3, 10)
T = datetime(2026, 3, 10, 10, tzinfo=timezone.utc)


def sheet(content, page, first_column):
    with ZipFile(BytesIO(content)) as archive:
        root = ET.fromstring(archive.read(f"xl/worksheets/sheet{page}.xml"))
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    headers = None
    data = []
    for row in root.iter(ns + "row"):
        values = {cell.attrib["r"].rstrip("0123456789"): "".join(cell.itertext()) for cell in row}
        if values.get("A") == first_column:
            headers = values
        elif headers:
            data.append({name: values.get(letter) for letter, name in headers.items()})
    return data


def test_confirmed_actors_match_staff_period_history_and_excel(tmp_path, two_synthetic_accounts):
    engine = create_engine("sqlite:///" + (tmp_path / "report-credit.db").as_posix())
    Base.metadata.create_all(engine)
    request = Request({"type": "http", "method": "GET", "scheme": "http", "path": "/",
                       "server": ("testserver", 80), "headers": []})
    request.state.auth_user = Principal(2, "manager", "Второй", "manager", permissions=PRESETS["manager"])
    try:
        with Session(engine) as db:
            db.add_all([Account(id=k, name=k, token_env="TEST") for k in (A, B)])
            for uid, name in ((1, "Первый"), (2, "Второй"), (3, "Первый")):
                db.add(User(id=uid, login=str(uid), display_name=name, role="manager",
                            password_hash="-", password_salt="-"))
            db.flush()
            for rid, cab in ((1, A), (2, A), (3, B)):
                db.add(Chat(id=rid, account_id=cab, wb_chat_id=str(rid), article="100"))
            db.add_all([ReviewSnapshot(id=10, account_id=A, feedback_id="same", rating=2, review_created_at=T),
                        ReviewSnapshot(id=11, account_id=B, feedback_id="same", rating=2, review_created_at=T)])
            db.flush()
            db.add_all([ReviewRatingAssessment(review_id=i, negative_at=T, negative_rating=2, last_rating=2,
                                              last_observed_at=T, applied_threshold=3) for i in (10, 11)])
            for rid, account, result, author in ((1, A, "rating_raised", 1), (2, A, "excluded", 2),
                                                 (3, B, "supplemented", None)):
                db.add(ManagerReport(id=rid, account_id=account, chat_id=rid, report_date=DAY, author_user_id=author,
                                     employee_name="Имя из карточки", status="complete", review_feedback_id="same",
                                     negative_result=result, updated_at=T+timedelta(hours=rid)))
            db.flush()
            db.add_all([ManagerReportOperation(id=i, account_id=cab, report_id=rid, client_key=f"test-{i}",
                        operation_type="replacement", amount_kopecks=100*i, operation_date=DAY)
                        for i,cab,rid in ((1,A,1),(2,B,3))])
            db.flush()

            def revision(rid, seconds, event, uid=None, operation_id=None, **changes):
                diff = {k: {"before": None, "after": v} for k,v in changes.items()}
                db.add(ManagerReportRevision(account_id=B if rid==3 else A, report_id=rid, operation_id=operation_id,
                       event=event, actor_user_id=uid, changes_json=json.dumps(diff), created_at=T+timedelta(seconds=seconds)))

            revision(2, 1, "report_edited", 2, status="complete", review_feedback_id="same", negative_result="deleted")
            revision(1, 2, "report_edited", 1, status="complete", review_feedback_id="same", negative_result="rating_raised")
            revision(1, 3, "operation_created", 3, operation_id=1)
            revision(1, 4, "operation_edited", 2, operation_id=1, purpose="Уточнение")
            # This changes the mutable report timestamp, not its result.
            revision(2, 8, "report_edited", 1, employee_name="Имя из карточки")
            revision(1, 9, "report_follow_up_opened", pending=True)
            revision(3, 3, "legacy_baseline", status="complete", review_feedback_id="same", negative_result="supplemented")
            db.add(ReplyActionLog(account_id=A, kind="review", source_id="same", actor_user_id=2,
                                  status="verified", text_sha256="hash", updated_at=T+timedelta(seconds=6)))
            # Next Moscow day, but still the same UTC date.
            later = datetime(2026, 3, 10, 21, 1, tzinfo=timezone.utc)
            revision(2, (later - T).total_seconds(), "report_edited", 3, negative_result="excluded")
            db.commit()

            summary = report_summary(db, account_id="all", date_from=DAY, date_to=DAY)
            staff = {(r["account_id"], r["employee_id"]): r for r in summary["employees"]}
            assert summary["negative"] == {"rating_raised": 1}
            assert summary["reviews"]["covered_negative_reported"] == 1
            assert summary["negative_summary"]["undated_outcomes"] == 1
            assert staff[A, 1]["completed_reports"] == 1 and staff[A, 1]["review_results_with_id"] == 0
            assert staff[A, 2]["review_results_with_id"] == 1 and staff[A, 2]["completed_reports"] == 1
            assert staff[A, 3]["operation_count"] == 1 and staff[A, 3]["reported_amount_kopecks"] == 100
            assert staff[B, None]["review_results_with_id"] == 0 and staff[B, None]["reported_amount_kopecks"] == 200
            assert sum(x["reported_amount_kopecks"] for x in staff.values()) == 300
            assert all(x["name"] != "Имя из карточки" for x in staff.values())
            assert staff_metrics(db, [A], DAY, DAY, kind="review")["items"][0]["employee_id"] == 2
            assert staff_metrics(db, [A], kind="review")["items"][0]["employee_id"] == 3
            current = report_summary(db, account_id=A)
            assert [r["employee_id"] for r in current["employees"] if r["review_results_with_id"]] == [3]
            row = db.get(ManagerReport, 1)
            assert row.author_user_id == 1 and row.employee_name == "Имя из карточки"

            span = Period(DAY, DAY, "all", "", "")
            dates = _rollup(db, span, {A: A, B: B}, include_facts=True)
            assert dates["totals"] == {"reports": 3, "completed": 3, "drafts": 0, "operations": 2, "amount_kopecks": 300,
                                       "refund_amount_kopecks": 0, "expense_amount_kopecks": 300}
            assert {(r["account_id"],r["employee_id"],r["date"],r["article"]) for r in dates["facts"]} == {
                (A,1,DAY,"100"),(A,2,DAY,"100"),(A,3,DAY,"100"),(B,None,DAY,"100")}
            assert sum(r["amount_kopecks"] for r in dates["facts"]) == 300
            filtered = Period(DAY, DAY, A, "#3", "")
            assert _rollup(db, filtered, {A:A})["totals"]["amount_kopecks"] == 100
            assert _rollup(db, Period(DAY,DAY,A,"Имя из карточки",""), {A:A})["totals"]["reports"] == 0

            history = report_excel(request, db, ReportFilters(date_from=DAY, date_to=DAY, employee="Имя из карточки"))
            reports = {r["ID отчёта"]:r for r in sheet(history.body, 1, "ID отчёта")}
            assert reports["1"]["Автор отчёта"] == "Первый (№1)"
            assert reports["1"]["Исполнитель по чату"] == "Первый (№1)"
            assert reports["1"]["Исполнитель по отзыву"] == "Второй"
            assert reports["2"]["Результат по отзыву"] == "Исключён из рейтинга"
            assert reports["2"]["Исход для сводки"] == "Удалён покупателем"
            assert not reports["2"]["Исполнитель по отзыву"]
            assert reports["3"]["Исполнитель по отзыву"] == "Автор не установлен"
            ops = {r["ID операции"]:r for r in sheet(history.body, 2, "ID операции")}
            assert ops["1"]["Автор записи операции"] == "Первый (№3)"
            assert ops["2"]["Автор записи операции"] == "Автор не установлен"
            periods = sheet(period_excel(request, db, span).body, 3, "Кабинет")
            assert {(r["Сотрудник"],r["Сумма операций, ₽"]) for r in periods if r["Операции"] == "1"} == {
                ("Первый (№3)", "1.00"), ("Автор не установлен", "2.00")}
    finally:
        engine.dispose()


def test_simultaneous_different_workers_keep_the_result_in_unknown_group():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            db.add(Account(id=A, name=A, token_env="TEST"))
            for uid in (1, 2):
                db.add(User(id=uid, login=str(uid), display_name=str(uid), role="employee",
                            password_hash="-", password_salt="-"))
            db.flush()
            db.add(Chat(id=1, wb_chat_id="chat", account_id=A))
            db.add(ReviewSnapshot(id=3, account_id=A, feedback_id="same", rating=2, review_created_at=T))
            db.flush()
            db.add(ManagerReport(id=1, account_id=A, chat_id=1, author_user_id=1, employee_name="Имя из карточки",
                                 status="complete", review_feedback_id="same", negative_result="deleted", report_date=DAY))
            db.flush()
            db.add(ManagerReportRevision(account_id=A, report_id=1, event="report_edited", actor_user_id=1,
                   changes_json='{"status":{"after":"complete"},"review_feedback_id":{"after":"same"},"negative_result":{"after":"deleted"}}',
                   created_at=T))
            db.add(ReplyActionLog(account_id=A, kind="review", source_id="same", actor_user_id=2,
                                  status="verified", text_sha256="hash", updated_at=T))
            db.commit()
            summary = report_summary(db, account_id=A, date_from=DAY, date_to=DAY)
            assert summary["unique_linked_reviews"] == 1
            assert [(r["employee_id"],r["name"]) for r in summary["employees"] if r["review_results_with_id"]] == [
                (None, "Автор не установлен")]
            assert staff_metrics(db, [A], DAY, DAY, kind="review")["items"][0]["employee_id"] is None
    finally:
        engine.dispose()
