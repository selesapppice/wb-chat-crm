"""Late edits must change the live totals, never the original scheduled result."""

from datetime import timedelta
from io import BytesIO
import json
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from fastapi.testclient import TestClient

from app import daily_reports, main, report_periods
from app.models import (DailyReportSchedule, DailyReportSnapshot, ManagerReport, ManagerReportOperation,
                        User)
from test_daily_reports import DAY, DUE, local_db as local_db


def setup(local_db, sign_in_pilot, first_day=DAY):
    client = TestClient(main.app)
    sign_in_pilot(client, local_db, "manager")
    with local_db.begin() as db:
        db.add(DailyReportSchedule(id=1, enabled=True, local_time="06:00", timezone_name="Europe/Moscow",
                                   next_day=first_day))
    return client


def summary(client, **filters):
    response = client.get("/api/report-period", params={"anchor": DAY.isoformat(), **filters})
    assert response.status_code == 200, response.status_code
    return response.json()


def test_daily_split_detects_reclassification_and_carries_legacy_unknown(local_db, sign_in_pilot):
    client = setup(local_db, sign_in_pilot)
    with local_db() as db:
        assert daily_reports.generate_due(db, DUE)
        assert daily_reports.generate_due(db, DUE + timedelta(days=1))
    with local_db.begin() as db:
        db.get(ManagerReportOperation, 1).operation_type = "replacement"
    scope = dict(period="week")
    data = summary(client, **scope)
    c = data["daily"]["comparison"]
    assert c["days_changed"] == 1 and c["delta"]["amount_kopecks"] == 0
    assert c["delta"]["refund_amount_kopecks"] == -12500
    assert c["delta"]["expense_amount_kopecks"] == 12500
    for group in ("by_account", "by_day", "by_employee", "by_product"):
        assert sum(r["expense_amount_kopecks"] for r in data[group]) == 12500
        assert not any(r["refund_amount_kopecks"] for r in data[group])
    with local_db.begin() as db:
        snapshot = db.get(DailyReportSnapshot, DAY)
        old = json.loads(snapshot.facts_json)
        assert old["version"] == 3
        old["version"] = 2
        for row in old["facts"]:
            row.pop("refund_amount_kopecks")
            row.pop("expense_amount_kopecks")
        snapshot.facts_json = json.dumps(old)
    c = summary(client, **scope)["daily"]["comparison"]
    assert c["days_compared"] == 2 and c["days_changed"] == 0
    assert c["saved"]["amount_kopecks"] == c["current"]["amount_kopecks"] == 12500
    assert c["current"]["expense_amount_kopecks"] == 12500
    assert c["saved"]["refund_amount_kopecks"] is None and c["delta"]["expense_amount_kopecks"] is None
    assert c["days"][1]["saved"]["expense_amount_kopecks"] == 0


def test_invalid_daily_split_does_not_change_live_reports(local_db, sign_in_pilot):
    client = setup(local_db, sign_in_pilot)
    with local_db() as db:
        assert daily_reports.generate_due(db, DUE)
        day = db.get(DailyReportSnapshot, DAY)
        data = json.loads(day.facts_json)
        data["facts"][0]["expense_amount_kopecks"] += 1
        day.facts_json = json.dumps(data)
        db.commit()
    result = summary(client)
    assert result["daily"]["comparison"]["days_unavailable"] == 1
    assert result["totals"]["refund_amount_kopecks"] == 12500


def test_live_summary_excludes_demo_chats(local_db, sign_in_pilot, monkeypatch):
    from app.models import Chat
    from app.config import Settings
    from app import reporting, report_filters
    settings = Settings(_env_file=None, app_mode="live", active_accounts="zhelezoglo", database_url="sqlite://")
    for module in (report_periods, reporting, report_filters):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    client = setup(local_db, sign_in_pilot)
    with local_db.begin() as db:
        db.get(Chat, 1).is_demo = True
    with local_db() as db:
        assert daily_reports.generate_due(db, DUE)
        assert reporting.report_summary(db, "zhelezoglo")["operation_count"] == 0
        _, selection = report_filters.report_selection(db, report_filters.ReportFilters(account_id="zhelezoglo"))
        assert not db.execute(selection).all()
    data = summary(client, account_id="zhelezoglo")
    assert data["totals"]["reports"] == data["totals"]["amount_kopecks"] == 0
    assert data["daily"]["snapshot"]["totals"] == data["totals"]


def test_correction_during_summary_is_visible_on_next_read_only(local_db, sign_in_pilot, monkeypatch):
    client = setup(local_db, sign_in_pilot)
    with local_db() as db:
        db.connection().exec_driver_sql("PRAGMA journal_mode=WAL")
        assert daily_reports.generate_due(db, DUE)
    original = report_periods._accounts

    def edit_after_first_select(db, scope):
        accounts = original(db, scope)
        with local_db.begin() as other:
            other.get(ManagerReportOperation, 1).amount_kopecks = 100
        return accounts

    with monkeypatch.context() as patch:
        patch.setattr(report_periods, "_accounts", edit_after_first_select)
        live = summary(client)
        assert live["totals"]["amount_kopecks"] == 12500
        assert live["daily"]["comparison"]["days_changed"] == 0
    assert summary(client)["daily"]["comparison"]["delta"]["amount_kopecks"] == -12400


def test_period_comparison_matches_excel_excludes_missing_days_and_detects_void(local_db, sign_in_pilot):
    client = setup(local_db, sign_in_pilot)
    with local_db() as db:
        assert daily_reports.generate_due(db, DUE)
        assert daily_reports.generate_due(db, DUE + timedelta(days=1))
        frozen = db.get(DailyReportSnapshot, DAY).facts_json
    with local_db.begin() as db:
        db.get(ManagerReportOperation, 1).voided_at = DUE + timedelta(days=1)
        # The offsetting amount on the next day must not hide that both days changed.
        for i, amount in [(2, 12500), (3, 89000)]:
            db.add(ManagerReportOperation(id=i, account_id="zhelezoglo", report_id=1, client_key=str(i),
                operation_type="outside_lk", operation_date=DAY + timedelta(days=i-1), amount_kopecks=amount))
    for params, days in [({"period":"week"},7), ({"period":"month"},31),
                         ({"period":"custom","date_from":DAY.isoformat(),"date_to":"2026-12-06"},3)]:
        data = summary(client, **params)
        assert data["totals"]["amount_kopecks"] == 101500
        c = data["daily"]["comparison"]
        assert c["days_total"] == days and c["days_unavailable"] == 0
        assert c["days_changed"] == c["days_saved"] == c["days_compared"] == 2
        assert c["current"]["amount_kopecks"] == c["saved"]["amount_kopecks"] == 12500
        assert c["delta"]["amount_kopecks"] == 0
        assert [r["delta"]["amount_kopecks"] for r in c["days"]] == [-12500, 12500]
        assert c["days"][1]["saved"]["operations"] == 0
        assert summary(client, **params, article="2")["daily"]["comparison"]["days_changed"] == 0
    out = client.get("/api/report-period.xlsx", params=params)
    assert out.status_code == 200
    with ZipFile(BytesIO(out.content)) as package:
        assert package.testzip() is None
        labels = [s.attrib["name"] for s in ET.fromstring(package.read("xl/workbook.xml")).findall(".//{*}sheet")]
        assert labels[-2:] == ["Сверка итогов", "Сверка по дням"]
        def cell(ix, addr):
            doc = ET.fromstring(package.read(f"xl/worksheets/sheet{ix}.xml"))
            return doc.find(f".//{{*}}c[@r='{addr}']/{{*}}v").text
        assert cell(1,"F5") == "1015.00" and cell(7,"F6") == "125.00"
        assert [cell(8, addr) for addr in ("R5","R6")] == ["-125.00","125.00"]
    with local_db() as db:
        assert db.get(DailyReportSnapshot, DAY).facts_json == frozen


def test_snapshot_filters_follow_identity_after_rename_and_preserve_cabinet_boundary(local_db, sign_in_pilot):
    client = setup(local_db, sign_in_pilot)
    with local_db.begin() as db:
        user = db.query(User).one()
        uid = user.id
        db.get(ManagerReport, 1).author_user_id = uid
    with local_db() as db:
        assert daily_reports.generate_due(db, DUE)
    with local_db.begin() as db:
        db.get(User, uid).display_name = "Новое имя"
    for employee in ["Новое имя", f"#{uid}"]:
        c = summary(client, employee=employee, article="1")["daily"]["comparison"]
        assert c["saved"]["reports"] == c["current"]["reports"] == 1
        assert c["days_changed"] == 0 and c["saved"]["operations"] == 0
    with local_db.begin() as db:
        # Simulate a cabinet connected only AFTER the original daily snapshot.
        saved = db.get(DailyReportSnapshot, DAY)
        payload = json.loads(saved.facts_json)
        payload["accounts"] = ["zhelezoglo"]
        payload["facts"] = [r for r in payload["facts"] if r["account_id"] == "zhelezoglo"]
        saved.facts_json = json.dumps(payload)
    for account in ("all", "darashina"):
        d = summary(client, account_id=account)["daily"]
        c = d["comparison"]
        assert d["snapshot"] is None and c["saved"] is c["current"] is c["delta"] is None
        assert c["days_unavailable"] == 1 and c["days_compared"] == 0
        assert c["days"][0]["reason"] and c["days"][0]["changed"] is None
    assert summary(client, account_id="zhelezoglo")["daily"]["comparison"]["days_compared"] == 1


def test_legacy_daily_lists_bad_json_and_duplicate_facts_do_not_hide_live_totals(local_db, sign_in_pilot):
    client = setup(local_db, sign_in_pilot)
    assert summary(client)["daily"]["comparison"]["days_saved"] == 0
    with local_db() as db:
        assert daily_reports.generate_due(db, DUE)
        rows = json.loads(db.get(DailyReportSnapshot, DAY).facts_json)["facts"]
    for raw, available in [(json.dumps(rows), True), ("bad",False), (json.dumps(rows+rows),False),
                           (json.dumps([dict(r, date="2020-01-02") for r in rows]),False)]:
        with local_db.begin() as db:
            db.get(DailyReportSnapshot, DAY).facts_json = raw
        data = summary(client)
        assert data["totals"]["amount_kopecks"] == 12500
        c = data["daily"]["comparison"]
        assert c["days_compared"] == int(available)
        if available:
            assert c["days_changed"] == 0
            assert c["saved"] == dict(data["totals"], refund_amount_kopecks=None, expense_amount_kopecks=None)
            assert c["delta"]["refund_amount_kopecks"] is None and c["delta"]["expense_amount_kopecks"] is None
        else:
            assert c["delta"] is None and c["days"][0]["reason"]
