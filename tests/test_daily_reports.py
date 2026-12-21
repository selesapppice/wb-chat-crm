from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import daily_reports, main, report_periods, services
from app.database import Base
from app.models import Account, Chat, DailyReportSchedule, DailyReportSnapshot, ManagerReport, ManagerReportOperation
from app.reporting import get_report_db
from app.workspace_modules import get_workspace_db


DAY = date(2026, 12, 4)
DUE = datetime(2026, 12, 5, 3, 0, tzinfo=timezone.utc)


@pytest.fixture
def local_db(tmp_path, monkeypatch, two_synthetic_accounts, owner_step_ready):
    engine = create_engine(f"sqlite:///{tmp_path/'daily.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as db:
        for i, cabinet in enumerate(("zhelezoglo", "darashina"), 1):
            db.add(Account(id=cabinet, name=cabinet, token_env="TEST", enabled=True))
            db.add(Chat(id=i, account_id=cabinet, wb_chat_id=str(i), article=str(i)))
            db.add(ManagerReport(id=i, account_id=cabinet, chat_id=i, report_date=DAY, employee_name="Архив"))
        db.add(ManagerReportOperation(id=1, account_id="zhelezoglo", report_id=1, client_key="one",
                                      operation_type="outside_lk", operation_date=DAY, amount_kopecks=12500))
    def database():
        with factory() as db:
            yield db
    monkeypatch.setattr(main, "auth_session_factory", factory)
    monkeypatch.setattr(main, "account_token", lambda *_: "")
    monkeypatch.setattr(services, "account_token", lambda *_: "")
    monkeypatch.setattr(daily_reports, "utcnow", lambda: DUE)
    main.app.dependency_overrides[get_report_db] = database
    main.app.dependency_overrides[main.get_db] = database
    main.app.dependency_overrides[get_workspace_db] = database
    try:
        yield factory
    finally:
        main.app.dependency_overrides.pop(get_report_db)
        main.app.dependency_overrides.pop(main.get_db)
        main.app.dependency_overrides.pop(get_workspace_db)
        engine.dispose()


def test_daily_schedule_permissions_and_snapshot_matches_selected_facts(local_db):
    owner = TestClient(main.app)
    schedule_url = "/api/report-period/schedule"
    settings = dict(enabled=True, timezone_name="Europe/Moscow", local_time="06:00", version=0)
    assert owner.put(schedule_url, json=settings).status_code == 403
    assert owner.post("/api/auth/setup", json=dict(login="boss", display_name="Начальник",
                                                    password="test-manager-password")).status_code == 201
    assert owner.post("/api/auth/users", json=dict(login="user", display_name="Сотрудник", role="manager",
                                                    password="test-worker-password")).status_code == 201
    worker = TestClient(main.app)
    assert worker.post("/api/auth/login", json=dict(login="user", password="test-worker-password")).status_code == 200
    assert worker.put(schedule_url, json=settings).status_code == 403
    assert owner.put(schedule_url, json={**settings,"timezone_name":"Bad/Timezone"}).status_code == 422
    assert owner.put(schedule_url, json=settings).json()["version"] == 1
    assert owner.put(schedule_url, json=settings).json()["version"] == 1
    assert owner.put(schedule_url, json={**settings, "local_time":"07:00"}).status_code == 409
    def run(stamp):
        with local_db() as db:
            return daily_reports.generate_due(db, stamp)
    assert not run(DUE-timedelta(seconds=1))
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(run, [DUE, DUE])) == [False, True]
    with local_db.begin() as db:
        db.get(ManagerReportOperation, 1).amount_kopecks = 15000
    def view(**filters):
        return worker.get("/api/report-period", params={"anchor": DAY.isoformat(), **filters}).json()
    result = view()
    assert result["daily"]["can_set_schedule"] is False
    assert result["totals"]["amount_kopecks"] == 15000
    snap = result["daily"]["snapshot"]
    assert snap["totals"]["amount_kopecks"] == 12500 and snap["totals"]["reports"] == 2
    assert datetime.fromisoformat(snap["generated_at"]) == DUE == datetime.fromisoformat(snap["scheduled_for"])
    assert view(account_id="darashina")["daily"]["snapshot"]["totals"]["operations"] == 0
    assert view(account_id="zhelezoglo", article="2")["daily"]["snapshot"]["totals"]["reports"] == 0
    assert view(employee="Архив")["daily"]["snapshot"]["totals"]["reports"] == 0
    assert owner.put(schedule_url, json={**settings,"enabled":False,"version":1}).json()["enabled"] is False
    assert not run(DUE+timedelta(days=1, hours=1))
    assert view()["daily"]["snapshot"] == snap


def test_local_clock_never_freezes_an_unfinished_moscow_day(local_db):
    from zoneinfo import ZoneInfo
    from app.daily_reports import _scheduled_for
    east = ZoneInfo("Asia/Vladivostok")
    assert _scheduled_for(DAY, "01:00", east) == datetime(2026, 12, 5, 15, tzinfo=timezone.utc)
    assert _scheduled_for(DAY, "07:00", east) == datetime(2026, 12, 4, 21, tzinfo=timezone.utc)
    assert _scheduled_for(DAY, "23:15", ZoneInfo("Europe/Kaliningrad")) == datetime(2026, 12, 4, 21, 15, tzinfo=timezone.utc)
    with local_db.begin() as db:
        db.add(DailyReportSchedule(id=1, enabled=True, next_day=DAY, local_time="01:00", timezone_name=east.key))
    with local_db() as db:
        assert not daily_reports.generate_due(db, DUE)
        assert not db.get(DailyReportSnapshot, DAY)
        assert daily_reports.generate_due(db, DUE + timedelta(hours=12))
        assert db.get(DailyReportSnapshot, DAY)


def test_daily_schedule_recovers_after_rollback_and_delayed_start(local_db, monkeypatch):
    with local_db.begin() as db:
        db.add(DailyReportSchedule(id=1, enabled=True, local_time="06:00", timezone_name="Europe/Moscow", next_day=DAY))
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise RuntimeError("interrupted")
        patch.setattr(report_periods, "_rollup", fail)
        with local_db() as db, pytest.raises(RuntimeError, match="interrupted"):
            daily_reports.generate_due(db, DUE)
    late = DUE + timedelta(days=2, hours=1)
    monkeypatch.setattr(daily_reports, "utcnow", lambda: late)
    daily_reports._catch_up(local_db)
    daily_reports._catch_up(local_db)
    with local_db() as db:
        assert db.scalar(select(func.count()).select_from(DailyReportSnapshot)) == 3
        assert db.get(DailyReportSchedule, 1).next_day == DAY+timedelta(days=3)
        row = db.get(DailyReportSnapshot, DAY)
        assert daily_reports._utc(row.scheduled_for) == DUE
        assert daily_reports._utc(row.generated_at) == late


def test_summary_hides_daily_and_note_but_keeps_comparison_and_day_navigation(local_db):
    pw = pytest.importorskip("playwright.sync_api")
    origin = "http://127.0.0.1:8138"
    client = TestClient(main.app, base_url=origin)
    assert client.post("/api/auth/setup", json=dict(login="boss", display_name="Начальник",
                                                    password="test-manager-password")).status_code == 201
    # Seed actual saved results through the synthetic API, independent of the removed controls.
    schedule = client.put("/api/report-period/schedule", json={
        "enabled": True, "timezone_name": "Europe/Moscow", "local_time": "06:00", "version": 0,
    })
    assert schedule.status_code == 200 and schedule.json()["enabled"]
    with local_db() as db:
        assert daily_reports.generate_due(db, DUE)
    note = "Сверить изменение суммы"
    selection = {"account_id": "all", "period": "day", "anchor": DAY.isoformat(), "article": "1"}
    saved = client.put("/api/report-period/note", params=selection, json={"text": note, "version": 0})
    assert saved.status_code == 200 and saved.json()["text"] == note
    writes, errors, payloads = [], [], []
    def serve(route):
        req, url = route.request, urlsplit(route.request.url)
        if url.netloc != "127.0.0.1:8138":
            errors.append("external request")
            return route.abort()
        if req.method != "GET":
            writes.append((req.method, url.path))
        headers = {k:v for k,v in req.headers.items() if k != "cookie"}
        resp = client.request(req.method, url.path + "?" + url.query, headers=headers, content=req.post_data)
        if url.path == "/api/report-period" and resp.status_code == 200:
            payloads.append(resp.json())
        route.fulfill(status=resp.status_code, headers={k:v for k,v in resp.headers.items()
                      if k not in ("content-length","content-encoding")}, body=resp.content)
    with pw.sync_playwright() as driver:
        browser = driver.chromium.launch()
        page = browser.new_page(service_workers="block")
        page.set_default_timeout(8000)
        page.route("**/*", serve)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(origin+"/workspace?section=reports&view=summary")
        filters = page.locator("#reportSummaryFilters")
        filters.locator('[name="account"]').select_option("all")
        filters.locator('[name="anchor"]').fill(DAY.isoformat())
        filters.locator('[name="article"]').fill("1")
        filters.get_by_role("button", name="Показать").click()
        coverage = page.locator("[data-comparison-coverage]")
        pw.expect(coverage).to_contain_text("1 из 1")
        pw.expect(page.locator('[data-comparison-metric="amount_kopecks"] td').first).to_contain_text("125")
        assert payloads[-1]["daily"]["snapshot"]["totals"]["amount_kopecks"] == 12500
        assert payloads[-1]["daily"]["can_set_schedule"] is True
        assert payloads[-1]["my_note"]["text"] == note
        assert payloads[-1]["notes"][0]["text"] == note

        def check_removed_blocks():
            panel = page.locator("#reportPanel")
            pw.expect(panel.locator(".daily-report, .daily-schedule, .report-notes, #reportNoteText")).to_have_count(0)
            for label in ("Ежедневный итог", "Дополнение к сводке", note):
                pw.expect(panel.get_by_text(label, exact=False)).to_have_count(0)
            pw.expect(panel.get_by_role("region", name="Сверка дневных итогов")).to_be_visible()

        check_removed_blocks()
        with local_db.begin() as db:
            db.get(ManagerReportOperation, 1).amount_kopecks = 15000
        filters.locator('[name="period"]').select_option("week")
        filters.locator('[name="article"]').fill("1")
        filters.get_by_role("button", name="Показать").click()
        pw.expect(coverage).to_contain_text("1 из 7")
        delta = page.locator('[data-comparison-metric="amount_kopecks"] [data-delta]')
        pw.expect(delta).to_contain_text("+25")
        pw.expect(page.locator('[data-comparison-metric="refund_amount_kopecks"] [data-delta]')).to_contain_text("+25")
        pw.expect(page.locator('[data-report-metric="refund_amount_kopecks"] strong')).to_contain_text("150")
        pw.expect(page.locator('[data-report-metric="expense_amount_kopecks"] strong')).to_contain_text("0")
        for width in (390, 1366):
            page.set_viewport_size({"width": width, "height": 850})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert page.locator(".report-amounts").evaluate(
                "node => [...node.querySelectorAll('strong')].every(x=>x.scrollWidth<=x.clientWidth+1)")
            check_removed_blocks()
        page.locator("details[data-comparison-days] > summary").click()
        assert page.evaluate("WbReportWorkspace.protectInteraction()")
        page.locator('[data-compare-day="2026-12-04"]').click()
        pw.expect(coverage).to_contain_text("1 из 1")
        pw.expect(filters.locator('[name="article"]')).to_have_value("1")
        pw.expect(filters.locator('[name="anchor"]')).to_have_value(DAY.isoformat())
        pw.expect(delta).to_contain_text("+25")
        assert payloads[-1]["my_note"]["text"] == note
        check_removed_blocks()
        page.locator("[data-comparison-back]").click()
        pw.expect(coverage).to_contain_text("1 из 7")
        pw.expect(filters.locator('[name="period"]')).to_have_value("week")
        pw.expect(delta).to_contain_text("+25")
        check_removed_blocks()
        assert "article=1" in page.locator("#reportSummaryExcel").get_attribute("href")
        assert "period=week" in page.locator("#reportSummaryExcel").get_attribute("href")
        assert not writes and not errors
        browser.close()
