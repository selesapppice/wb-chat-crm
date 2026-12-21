"""The analytics count unique review outcomes and actual financial operations."""

from datetime import date, datetime
import json
from io import BytesIO
from zipfile import ZipFile

from starlette.requests import Request
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models import Account, Chat, ManagerReport, ManagerReportOperation, ManagerReportRevision, ReviewSnapshot
from app.report_export import report_excel
from app.report_filters import REPORT_OUTCOME_LABELS, ReportFilters
from app.reporting import EditReport, edit_report, list_reports, report_summary


def test_last_report_owns_review_and_nonreturn_expenses_remain_visible(two_synthetic_accounts):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            db.add_all([
                Account(id="zhelezoglo", name="Железогло", token_env="Z", enabled=True),
                Account(id="darashina", name="Дарашина", token_env="D", enabled=True),
            ])
            db.flush()
            db.add_all([
                Chat(id=1, account_id="zhelezoglo", wb_chat_id="z-1", article="100"),
                Chat(id=2, account_id="zhelezoglo", wb_chat_id="z-2", article="100"),
                Chat(id=3, account_id="zhelezoglo", wb_chat_id="z-3", article="100"),
                Chat(id=4, account_id="darashina", wb_chat_id="d-1", article="200"),
                ReviewSnapshot(account_id="zhelezoglo", feedback_id="f1", nm_id="100", rating=2,
                               review_created_at=datetime(2026, 12, 5)),
                ReviewSnapshot(account_id="zhelezoglo", feedback_id="f2", nm_id="100", rating=2,
                               review_created_at=datetime(2026, 12, 5),
                               status_code="temporarily_hidden", status_explicit=True),
                ReviewSnapshot(account_id="darashina", feedback_id="f1", nm_id="200", rating=2,
                               review_created_at=datetime(2026, 12, 5)),
            ])
            db.flush()
            reports = [
                ManagerReport(account_id="zhelezoglo", chat_id=1, nm_id="100", employee_name="Анна",
                              report_date=date(2026, 12, 5), status="complete", review_feedback_id="f1",
                              negative_result="deleted", updated_at=datetime(2026, 12, 5, 10)),
                ManagerReport(account_id="zhelezoglo", chat_id=2, nm_id="100", employee_name="Борис",
                              report_date=date(2026, 12, 5), status="complete", review_feedback_id="f1",
                              negative_result="supplemented", updated_at=datetime(2026, 12, 5, 11)),
                ManagerReport(account_id="zhelezoglo", chat_id=3, nm_id="100", employee_name="Анна",
                              report_date=date(2026, 12, 5), status="complete", review_feedback_id="f2",
                              negative_result="temporarily_hidden", updated_at=datetime(2026, 12, 5, 12)),
                ManagerReport(account_id="darashina", chat_id=4, nm_id="200", employee_name="Вера",
                              report_date=date(2026, 12, 5), status="complete", review_feedback_id="f1",
                              negative_result="deleted", updated_at=datetime(2026, 12, 5, 13)),
            ]
            db.add_all(reports)
            db.flush()
            for report in reports:
                db.add(ManagerReportRevision(account_id=report.account_id, report_id=report.id,
                    event="report_edited", created_at=report.updated_at,
                    changes_json=json.dumps({k: {"before": None, "after": getattr(report, k)}
                        for k in ("status", "review_feedback_id", "negative_result")})))
            db.add_all([
                ManagerReportOperation(report_id=reports[1].id, account_id="zhelezoglo", client_key="comp",
                                       operation_date=date(2026, 12, 5), operation_type="partial_compensation",
                                       amount_kopecks=25_000),
                ManagerReportOperation(report_id=reports[1].id, account_id="zhelezoglo", client_key="other",
                                       operation_date=date(2026, 12, 5), operation_type="other_expense",
                                       amount_kopecks=7_000),
            ])
            db.commit()

            z = report_summary(db, account_id="zhelezoglo", date_from=date(2026, 12, 5),
                               date_to=date(2026, 12, 5))
            assert z["completed"] == 3
            assert z["negative"] == {"supplemented": 1, "temporarily_hidden": 1}
            assert z["unique_linked_reviews"] == 2
            assert z["reviews"]["negative"] == 2
            assert z["reviews"]["covered_negative_reported"] == 1
            assert z["reviews"]["temporarily_hidden_explicit"] == 1
            staff, = z["employees"]
            assert staff["name"] == "Автор не установлен" and staff["employee_id"] is None
            assert staff["review_results_with_id"] == 2
            assert staff["operation_count"] == 2
            assert staff["returns_with_amount"] == 0
            assert staff["reported_amount_kopecks"] == 32_000
            assert z["operation_count"] == 2
            assert z["operation_amount_kopecks"] == 32_000
            assert z["returns"]["partial_compensation"] == {"count": 1, "amount_kopecks": 25_000}
            assert z["returns"]["other_expense"] == {"count": 1, "amount_kopecks": 7_000}
            product = next(row for row in z["products"] if row["nm_id"] == "100")
            assert product["reported_returns"] == 0
            assert product["operation_count"] == 2
            assert product["reported_amount_kopecks"] == 32_000

            all_cabinets = report_summary(db, account_id="all", date_from=date(2026, 12, 5),
                                          date_to=date(2026, 12, 5))
            assert all_cabinets["unique_linked_reviews"] == 3
            assert all_cabinets["reviews"]["covered_negative_reported"] == 2
            assert {(row["account_id"], row["employee_id"]): row["review_results_with_id"] for row in all_cabinets["employees"]} == {
                ("zhelezoglo", None): 2, ("darashina", None): 1,
            }
    finally:
        engine.dispose()


def test_reported_outcomes_separate_intermediate_and_unconfirmed_labels_from_coverage():
    day = date(2026, 12, 4)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    request = Request({"type": "http", "method": "GET", "scheme": "http", "path": "/",
                       "server": ("testserver", 80), "headers": []})
    try:
        with Session(engine) as db:
            for account in ("zhelezoglo", "darashina"):
                db.add(Account(id=account, name=account, token_env="TEST"))
            # The fourth and fifth reports have known reviews, but neither
            # entered the negative cohort in the reporting period.
            rows = [
                ("low-up", 2, 4, "rating_raised"), ("low-hide", 2, 4, "temporarily_hidden"),
                ("low-generated", 1, 4, "generated"), ("positive", 5, 4, "rating_raised"),
                ("older", 2, 2, "deleted"), ("wrong-cabinet", 1, 4, "excluded"),
            ]
            for i, (feedback, rating, publication_day, outcome) in enumerate(rows, start=1):
                account = "darashina" if feedback == "wrong-cabinet" else "zhelezoglo"
                db.add(ReviewSnapshot(account_id=account, feedback_id=feedback, rating=rating,
                                      review_created_at=datetime(2026, 12, publication_day)))
                db.add(Chat(id=i, account_id="zhelezoglo", wb_chat_id=str(i)))
                db.add(ManagerReport(id=i, account_id="zhelezoglo", chat_id=i, employee_name="Тест",
                                     report_date=day, status="complete", negative_result=outcome, review_feedback_id=feedback))
                db.add(ManagerReportRevision(account_id="zhelezoglo", report_id=i, event="report_edited",
                    created_at=datetime(2026, 12, 4, 12), changes_json=json.dumps({k: {"before": None, "after": v}
                        for k, v in {"status": "complete", "review_feedback_id": feedback, "negative_result": outcome}.items()})))
            db.commit()
            summary = report_summary(db, account_id="zhelezoglo", date_from=day, date_to=day)
            outcomes = {r["code"]: (r["reported"], r["incoming_negative"], r["counts_as_final"])
                        for r in summary["negative_outcomes"]}
            assert outcomes["rating_raised"] == (2, 1, True)
            assert outcomes["temporarily_hidden"] == (1, 1, False)
            assert outcomes["generated"] == (1, 1, False)
            assert outcomes["deleted"] == (1, 1, True)
            assert outcomes["excluded"] == (0, 0, True)
            assert summary["unique_linked_reviews"] == 5
            assert summary["reviews"]["negative"] == 3
            assert summary["reviews"]["covered_negative_reported"] == 2
            assert summary["reviews"]["coverage_percent"] == 33.3
            for code in ("rating_raised", "temporarily_hidden", "generated"):
                updated = edit_report(1, EditReport(account_id="zhelezoglo", negative_result=code), request, db)
                assert updated["negative_result"] == code
                filters = ReportFilters(account_id="zhelezoglo", result=code)
                history = list_reports(request, db, filters, page=1, page_size=20)
                assert 1 in [report["id"] for report in history["reports"]]
                assert all(report["negative_result"] == code for report in history["reports"])
                with ZipFile(BytesIO(report_excel(request, db, filters).body)) as workbook:
                    assert REPORT_OUTCOME_LABELS[code] in workbook.read("xl/worksheets/sheet1.xml").decode()
    finally:
        engine.dispose()
