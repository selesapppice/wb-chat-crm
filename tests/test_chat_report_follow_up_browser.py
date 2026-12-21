"""Exercise a returning buyer in the normal chat UI against a disposable SQLite database."""
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import main, services
from app.config import Settings
from app.database import Base
from app.models import Account, Chat, ManagerReport, Message, User
from app.report_follow_up import open_report_follow_ups
from app.reporting import get_report_db
from app.user_auth import AUTH_COOKIE, issue_session
from app.workspace_modules import get_workspace_db


def test_chat_report_indicator_follow_up_conflict_and_permissions(tmp_path, monkeypatch, two_synthetic_accounts):
    pw = pytest.importorskip("playwright.sync_api")
    origin = "http://127.0.0.1:8137"
    first, second = "zhelezoglo", "darashina"
    engine = create_engine(f"sqlite:///{tmp_path/'report.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    base = datetime(2026, 1, 2, tzinfo=timezone.utc)
    with factory.begin() as db:
        for uid in (1, 2):
            db.add(User(id=uid, login=f"test{uid}", display_name=f"Оператор {uid}", role="employee",
                        password_hash="fixture", password_salt="fixture", active=True))
        for idx, cab in enumerate((first, second), 1):
            db.add(Account(id=cab, name=cab, token_env="TEST", enabled=True))
            db.add(Chat(id=idx, account_id=cab, wb_chat_id="same-wb", buyer_name=f"Диалог {idx}", is_demo=True))
            db.add(ManagerReport(id=idx, account_id=cab, chat_id=idx, employee_name="Оператор",
                                 author_user_id=idx, report_date=date(2026, 1, 1), status="complete",
                                 negative_result="supplemented", comment="Исходный результат", follow_up_handled_at=base))
        db.flush()
        from app.models import ReviewSnapshot
        for i, fid in enumerate(("first/feedback", "new/feedback")):
            db.add(ReviewSnapshot(account_id=first, feedback_id=fid, nm_id="100", rating=1 + i * 4,
                                  review_created_at=base + timedelta(minutes=i)))
        token = issue_session(db, db.get(User, 1))

    def database():
        with factory() as db:
            yield db
    for dependency in (main.get_db, get_report_db, get_workspace_db):
        monkeypatch.setitem(main.app.dependency_overrides, dependency, database)
    monkeypatch.setattr(main, "auth_session_factory", factory)
    monkeypatch.setattr(main, "settings", Settings(_env_file=None, app_mode="demo", database_url=str(engine.url)))
    monkeypatch.setattr(main, "account_token", lambda *_: "")
    monkeypatch.setattr(services, "account_token", lambda *_: "")

    def incoming(cab, chat_id, msg_id):
        with factory.begin() as db:
            at = base + timedelta(minutes=msg_id)
            msg = Message(id=msg_id, account_id=cab, chat_id=chat_id, sender="buyer", delivery_status="received",
                          occurred_at=at, wb_event_id=f"fixture-{msg_id}", text=f"Новое обращение {msg_id}")
            db.add(msg)
            db.flush()
            open_report_follow_ups(db, cab, {chat_id: msg})
            db.get(Chat, chat_id).updated_at = datetime.now(timezone.utc)

    client = TestClient(main.app, base_url=origin)
    client.cookies.set(AUTH_COOKIE, token)
    conflicts = []
    writes, errors = [], []

    def serve(route):
        req, url = route.request, urlsplit(route.request.url)
        if url.netloc != urlsplit(origin).netloc:
            errors.append("external request")
            return route.abort()
        if req.method not in {"GET", "HEAD"}:
            writes.append((req.method, url.path))
            if url.path not in {"/api/reports/1", "/api/reports/1/follow-up/complete"}:
                errors.append("unexpected write: " + url.path)
                return route.abort()
        if conflicts and url.path.endswith("/follow-up/complete"):
            incoming(first, 1, conflicts.pop())
        response = client.request(req.method, url.path + "?" + url.query, headers=req.headers, content=req.post_data)
        headers = {k:v for k,v in response.headers.items() if k not in ("content-length", "content-encoding")}
        route.fulfill(status=response.status_code, headers=headers, body=response.content)

    try:
        with pw.sync_playwright() as driver:
            browser = driver.chromium.launch()
            page = browser.new_page(viewport={"width": 1440, "height": 900}, service_workers="block")
            page.set_default_timeout(6000)
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.route("**/*", serve)
            page.goto(origin + "/?account_id=zhelezoglo&chat_id=1")
            expect = pw.expect
            status, modal = page.locator("#chatReportStatus"), page.locator("#reportModal")
            expect(status).to_have_text("Отчёт заполнен")
            expect(status).to_be_visible()
            assert status.evaluate("e => !!e.closest('.buyer-line')")
            page.locator("#reportButton").click()
            comment = page.locator('#reportForm [name=comment]')
            comment.fill("До повторного обращения")
            page.locator('[data-close="reportModal"]').click()
            page.locator("#reportButton").click()
            expect(comment).to_have_value("До повторного обращения")
            page.locator('[data-close="reportModal"]').click()
            incoming(first, 1, 10)
            expect(status).to_have_text("Повторное обращение", timeout=10000)
            expect(status).to_be_visible()
            expect(modal).to_be_hidden()
            page.locator("#reportButton").click()
            form = page.locator("#reportForm")
            expect(comment).to_have_value("До повторного обращения")
            expect(form.locator("[name=negative_result]")).to_have_value("supplemented")
            expect(page.locator("#completeReport")).to_be_hidden()
            with page.expect_response(lambda r:r.request.method == "PATCH" and r.url.endswith("/reports/1")):
                comment.fill("Проверено сотрудником")
            expect(page.locator("#finishFollowUp")).to_be_enabled()
            conflicts.append(11)
            page.locator("#finishFollowUp").click()
            newer = page.get_by_role("button", name="Посмотреть в чате")
            expect(newer).to_be_visible()
            expect(comment).to_have_value("Проверено сотрудником")
            newer.click()
            expect(modal).to_be_hidden()
            expect(page.locator('[data-message-id="11"]')).to_be_focused()
            page.locator("#reportButton").click()
            writes.clear()
            page.get_by_role("button", name="Завершить повторную обработку").click()
            expect(page.locator("#reportFollowUp")).to_be_hidden()
            expect(status).to_have_text("Отчёт заполнен")
            expect(status).to_be_visible()
            assert status.evaluate("e => !!e.closest('.buyer-line')")
            assert writes == [("POST", "/api/reports/1/follow-up/complete")]
            with factory() as db:
                report = db.get(ManagerReport, 1)
                assert (report.report_date, report.negative_result, report.comment) == (
                    date(2026, 1, 1), "supplemented", "Проверено сотрудником")
                assert not report.follow_up_pending and db.scalar(select(func.count()).select_from(ManagerReport)) == 2
            page.locator('[data-close="reportModal"]').click()
            page.locator("#reportButton").click()
            form.locator("[name=negative_result]").select_option("generated")
            expect(page.locator("#reportReplacement")).to_be_visible()
            form.locator("[name=review_feedback_id]").fill("first/feedback")
            form.locator("[name=replacement_feedback_id]").fill("new/feedback")
            expect(page.locator("#reportReplacementStatus")).to_have_attribute("data-verified", "true")
            expect(page.locator("#reportReplacementLink")).to_be_visible()
            for width in (1440, 1024, 768, 390):
                page.set_viewport_size({"width": width, "height": 900})
                page.screenshot(path=str(tmp_path / f"report-{width}.png"), full_page=True)
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
                comment.scroll_into_view_if_needed()
                expect(comment).to_be_in_viewport()
                box = comment.bounding_box()
                assert box and box["x"] >= 0 and box["x"] + box["width"] <= width, width
                page.screenshot(path=str(tmp_path / f"report-bottom-{width}.png"))
            page.set_viewport_size({"width": 1440, "height": 900})
            page.locator('[data-close="reportModal"]').click()
            page.locator("#reportButton").click()
            expect(form.locator("[name=replacement_feedback_id]")).to_have_value("new/feedback")
            with page.expect_response(lambda r:r.request.method == "PATCH" and r.url.endswith("/reports/1")):
                form.locator("[name=negative_result]").select_option("supplemented")
            expect(page.locator("#reportReplacement")).to_be_hidden()
            with factory() as db:
                assert db.get(ManagerReport, 1).replacement_feedback_id is None
            page.locator('[data-close="reportModal"]').click()
            incoming(second, 2, 20)
            page.locator('[data-account-tab="darashina"]').click()
            expect(status).to_have_text("Отчёт другого сотрудника")
            expect(modal).to_be_hidden()
            expect(page.locator("#reportButton")).to_be_disabled()
            assert client.get("/api/reports/2?account_id=darashina").status_code == 404
            assert not errors
            browser.close()
    finally:
        client.close()
        engine.dispose()
