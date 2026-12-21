"""Use the production workspace and API against an isolated SQLite with no network."""
from datetime import date, datetime
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urljoin

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app import main
from app.reporting import get_report_db
from app.database import Base
from app.models import Chat, ChatReadCoverageStart, ChatUnreadInterval, Message, User, ManagerReport, ManagerReportRevision
from app.models import Account, OfficialOrderFeedSnapshot, ReturnSnapshot, ReviewSnapshot, SalesReportOperation
from app.question_repository import QuestionSnapshot
from app.workspace_modules import get_workspace_db


ROOT = Path(__file__).resolve().parents[1]
OVERVIEW = "/api/workspace/analytics/overview"
ORIGIN = "http://overview.test"


def test_overview_from_workspace_on_two_screens_and_out_of_order_responses(
    tmp_path, monkeypatch, sign_in_pilot, two_synthetic_accounts,
):
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright

    engine = create_engine(f"sqlite:///{tmp_path / 'overview.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        for account, name in (("zhelezoglo", "Железогло"), ("darashina", "Дарашина")):
            db.add(Account(id=account, name=name, token_env="TEST"))
        db.add_all([
            SalesReportOperation(account_id="zhelezoglo", report_id="77", rrd_id="1", rid="rid/1", nm_id="101", operation="sale", event_date=date(2026,12,4)),
            SalesReportOperation(account_id="darashina", report_id="77", rrd_id="1", rid="rid/1", nm_id="101", operation="sale", event_date=date(2026,12,4)),
            SalesReportOperation(account_id="darashina", report_id="77", rrd_id="2", rid="kept", nm_id="101", operation="sale", event_date=date(2026,12,4)),
            ReviewSnapshot(account_id="zhelezoglo", feedback_id="same-review", rating=5, nm_id="101",
                           review_created_at=datetime(2026, 12, 4), seller_answer_text="Спасибо",
                           status_explicit=True, status_code="complaint_approved"),
            ReviewSnapshot(account_id="darashina", feedback_id="same-review", rating=1, nm_id="101",
                           review_created_at=datetime(2026, 12, 5), raw_json='{"feedbackInfo":{"isHidden":true}}'),
            ReviewSnapshot(account_id="zhelezoglo", feedback_id="no-answer", rating=3, nm_id="101",
                           review_created_at=datetime(2026, 12, 6), raw_json='{"isAnswered":false}'),
            ReviewSnapshot(account_id="zhelezoglo", feedback_id="stars-only", rating=5, nm_id="101",
                           review_created_at=datetime(2026, 12, 7),
                           raw_json='{"_official_source":"wb_feedback_api","answer":null,"productValuation":5,'
                                    '"text":"","pros":"","cons":"","video":null,"bables":[],"photoLinks":[]}'),
            QuestionSnapshot(account_id="darashina", question_id="Q/one", nm_id="101",
                             question_created_at=datetime(2026, 12, 5), is_answered=True),
            QuestionSnapshot(account_id="zhelezoglo", question_id="Q/one", nm_id="101",
                             question_created_at=datetime(2026, 12, 4), is_answered=False),
            ReturnSnapshot(account_id="darashina", request_number="claim one", rid="rid/1",
                           raw_json='{"id":"claim one","srid":"rid/1","nm_id":101,"dt":"2026-12-05","status":2}'),
            OfficialOrderFeedSnapshot(account_id="darashina", srid="rid/1", nm_id="101", created_at_wb="2026-12-05"),
            OfficialOrderFeedSnapshot(account_id="zhelezoglo", srid="rid/1", nm_id="101", created_at_wb="2026-12-04"),
        ])
        db.add_all([User(id=n, login=f"agent{n}", display_name=f"Менеджер {n}", role="employee",
                         password_hash="-", password_salt="-") for n in (1, 2)])
        from app.models import ReturnHistorySnapshot
        for acct in ("zhelezoglo", "darashina"):
            db.add(ReturnHistorySnapshot(account_id=acct, sale_id="R-1", rid="rid/1", nm_id="101",
                                         event_date=datetime(2026,12,5), amount=11999.50))
        from app import staff_analytics
        monkeypatch.setattr(staff_analytics, "utcnow", lambda: datetime(2026, 12, 8))
        db.add(Chat(id=1, wb_chat_id="shared", account_id="zhelezoglo"))
        db.add(Chat(id=2, wb_chat_id="waiting", account_id="zhelezoglo", unread=1))
        for account in ("zhelezoglo", "darashina"):
            db.add(ChatReadCoverageStart(account_id=account, started_at=datetime(2026, 12, 2)))
        db.add_all([
            ChatUnreadInterval(account_id="zhelezoglo", chat_id=1, opened_at=datetime(2026,12,2),
                               closed_at=datetime(2026,12,5,8), reader_user_id=1),
            ChatUnreadInterval(account_id="zhelezoglo", chat_id=1, opened_at=datetime(2026,12,5,9),
                               closed_at=datetime(2026,12,5,10), reader_user_id=2),
            ChatUnreadInterval(account_id="zhelezoglo", chat_id=2, opened_at=datetime(2026,12,5,11)),
        ])
        for uid in (1, 2):
            db.add(Message(account_id="zhelezoglo", chat_id=1, sender="seller", actor_user_id=uid,
                           occurred_at=datetime(2026, 12, 5, 10, uid), delivery_status="sent", wb_event_id=f"e{uid}"))
        db.add(ManagerReport(account_id="zhelezoglo", id=1, chat_id=1, status="complete",
                             negative_result="generated", review_feedback_id="no-answer",
                             replacement_feedback_id="stars-only"))
        db.add(ManagerReportRevision(account_id="zhelezoglo", report_id=1, event="report_edited", actor_user_id=1,
               created_at=datetime(2026, 12, 5, 10, 3), changes_json='{"status":{"before":"draft","after":"complete"}}'))
        db.commit()
    factory = sessionmaker(bind=engine)
    def database():
        with factory() as db:
            yield db
    from app.negative_feedback import get_negative_db
    monkeypatch.setitem(main.app.dependency_overrides, get_negative_db, database)
    monkeypatch.setitem(main.app.dependency_overrides, get_workspace_db, database)
    monkeypatch.setitem(main.app.dependency_overrides, get_report_db, database)
    monkeypatch.setitem(main.app.dependency_overrides, main.get_db, database)
    monkeypatch.setattr(main, "auth_session_factory", factory)
    client = TestClient(main.app)
    sign_in_pilot(client, factory)
    errors, unexpected, held = [], [], []
    hold = {"path": None, "period": None}

    def intercept(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "overview.test" or req.method != "GET":
            unexpected.append((req.method, url.hostname))
            return route.abort()
        if url.path == "/workspace":
            response = client.get("/workspace?" + url.query, follow_redirects=False)
            assert response.status_code == 200
            return route.fulfill(content_type="text/html; charset=utf-8", body=response.content)
        if url.path.startswith("/static/"):
            return route.fulfill(path=ROOT / "app/static" / Path(url.path).name)
        if url.path == "/favicon.ico":
            return route.fulfill(status=204)
        if url.path == "/api/workspace/meta":
            return route.fulfill(json={"accounts": [{"id": a, "name": n} for a,n in
                                  (("zhelezoglo","Железогло"), ("darashina","Дарашина"))], "mode":"live", "sources":[]})
        if url.path not in {"/api/workspace/analytics/staff", "/api/analytics/products", "/api/analytics/products/fg", OVERVIEW, OVERVIEW + "/records", "/api/workspace/questions",
                            "/api/workspace/question-products", "/api/auth/me", "/api/workspace/analytics",
                            "/api/report-summary", "/api/negative-feedback/threshold", "/api/analytics/finance"}:
            unexpected.append(url.path)
            return route.abort()
        response = client.get(url.path + "?" + url.query)
        response.raise_for_status()
        if hold["path"] == url.path and hold["period"] == parse_qs(url.query).get("period", [""])[0]:
            held.append((route, response))
            hold["path"] = None
        else:
            route.fulfill(content_type="application/json", body=response.content)

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get("CRM_TEST_CHROMIUM_PATH"))
            page = browser.new_page(viewport={"width": 1280, "height": 800}, timezone_id="America/New_York")
            page.set_default_timeout(6000)
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.route("**/*", intercept)
            page.goto(ORIGIN + "/workspace?section=analytics&account_id=all")
            area = page.locator(".ov-detail")
            expect(page.locator(".ov-card")).to_have_count(4)

            def choose(section, metric):
                page.locator(".ov-card").filter(has_text=section).click()
                area.get_by_label("Показатель").select_option(metric)

            def record(section, cabinet, field, value):
                area.get_by_role("button", name="Показать записи").click()
                expect(area.get_by_role("heading", name="Записи в числителе · 1")).to_be_visible()
                link = area.get_by_role("link")
                expect(link).to_have_count(1)
                assert parse_qs(urlsplit(link.get_attribute("href")).query) == {
                    "section": [section], "account_id": [cabinet], field: [value]}
                return link

            choose("Отзывы", "answer_pct")
            expect(area.locator(".ov-value")).to_have_text("25 %")
            area.get_by_role("button", name="Только оценка без ответа · 1").click()
            expect(area.get_by_label("Показатель")).to_have_value("review_rating_only")
            expect(area.locator(".ov-row")).to_contain_text("stars-only")
            expect(area.locator(".ov-row")).to_contain_text("Только оценка без ответа")
            area.get_by_role("button", name="Ответ не определён · 1").click()
            expect(area.locator(".ov-row")).to_contain_text("same-review")
            expect(area.locator(".ov-row")).to_contain_text("Ответ не определён")
            choose("Отзывы", "answer_pct")
            record("reviews", "zhelezoglo", "feedback_id", "same-review")
            area.get_by_text("Значения по датам", exact=True).click()
            expect(area.locator(".ov-line")).to_have_count(4)
            expect(area.locator(".ov-line").first).to_contain_text("100 %")
            expect(area.locator(".ov-line").nth(1)).to_contain_text("Нет данных")
            expect(area.locator(".ov-line").nth(2)).to_contain_text("0 %")
            expect(area.locator(".ov-line").last).to_contain_text("0 %")
            area.get_by_role("button", name="Скрыть записи").click()
            hold.update(path=OVERVIEW + "/records", period="all")
            with page.expect_request(lambda r: urlsplit(r.url).path.endswith("/overview/records")):
                area.get_by_role("button", name="Показать записи").click()
            choose("Вопросы", "question_pct")
            record("questions", "darashina", "question_id", "Q/one")
            delayed, old_records = held.pop()
            delayed.fulfill(content_type="application/json", body=old_records.content)
            page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
            expect(area.get_by_label("Показатель")).to_have_value("question_pct")
            expect(area.get_by_role("link")).to_contain_text("Q/one")
            choose("Жалобы", "approval_pct")
            expect(area.locator(".ov-value")).to_have_text("100 %")
            record("reviews", "zhelezoglo", "feedback_id", "same-review")
            choose("Возвраты", "orders_claim_pct")
            expect(area.locator(".ov-value")).to_have_text("50 %")
            record("orders", "darashina", "srid", "rid/1")
            area.get_by_label("Показатель").select_option("returned_orders_pct")
            expect(area.locator(".ov-value")).to_have_text("100 %")
            area.get_by_label("Показатель").select_option("history_returns")
            expect(area.locator(".ov-value")).to_have_text("2")
            area.get_by_label("Показатель").select_option("return_rate_pct")
            expect(area.locator(".ov-value")).to_have_text("66,67 %")
            area.get_by_role("button", name="Показать записи").click()
            expect(area.locator(".ov-row")).to_have_count(2)
            expect(area.locator(".ov-row").first).to_contain_text("Отчёт WB: 77")
            expect(area.locator(".ov-row a")).to_have_count(0)
            area.get_by_label("Показатель").select_option("claim_approved")
            area.get_by_role("button", name="Показать записи").click()
            link = area.get_by_role("link")
            expect(link).to_have_count(1)
            assert parse_qs(urlsplit(link.get_attribute("href")).query) == {
                "section": ["returns"], "account_id": ["darashina"], "request_number": ["claim one"]}

            page.locator('[data-analytics-tab="finance"]').click()
            expect(page.locator("[data-fin-group=returns] strong")).to_have_text("—")
            expect(page.locator("[data-fin-group=wb_history] strong")).to_have_text("2")
            page.set_viewport_size({"width":390, "height":840})
            page.locator("[data-fin-product]").filter(has_text="Дарашина").click()
            expect(page.locator(".fin-wb-history li")).to_have_count(1)
            expect(page.locator(".fin-wb-history li")).to_contain_text("R-1")
            expect(page.locator(".fin-wb-history li")).to_contain_text("Дарашина")
            expect(page.locator(".fin-wb-history li a")).to_have_count(1)
            assert parse_qs(urlsplit(page.locator(".fin-wb-history li a").get_attribute("href")).query)["request_number"] == ["claim one"]
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.locator("[data-fin-reset]").click()
            expect(page.locator("[data-fin-product]")).to_have_count(2)
            page.set_viewport_size({"width":1280, "height":800})
            page.locator('[data-analytics-tab="negative"]').click()
            expect(page.locator('[data-negative-group="all"] strong')).to_have_text("2")
            expect(page.locator('[data-negative-group="covered"] strong')).to_have_text("1")
            page.locator('[data-negative-group="covered"]').click()
            expect(page.locator("[data-negative-replacement] a")).to_contain_text("stars-only")
            expect(page.locator("[data-negative-records] tbody tr")).to_have_count(1)
            page.set_viewport_size({"width": 390, "height": 844})
            page.locator('[data-negative-group="remaining"]').click()
            expect(page.locator("[data-negative-records] tbody")).to_contain_text("same-review")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), page.evaluate(
                """[...document.querySelectorAll('#content *')].filter(e=> e.getBoundingClientRect().right > innerWidth
                && !e.closest('.an-table-wrap')).slice(0,7).map(e=>[e.tagName,e.className,e.clientWidth])""")
            page.locator("[data-negative-close]").click()
            expect(page.locator("[data-negative-panel]")).to_be_hidden()
            page.set_viewport_size({"width": 1280, "height": 800})
            page.locator('[data-analytics-tab="products"]').click()
            expect(page.locator("[data-an-orders]")).to_contain_text("1 из 2")
            expect(page.locator("[data-an-returns] strong")).to_contain_text("2 из 2")
            expect(page.locator("[data-an-history-returns] strong")).to_have_text("2")
            expect(page.locator("[data-an-buyouts]")).to_contain_text("66,67%")
            page.locator('[data-an-setting="metric"]').select_option("return_rate_pct")
            page.locator('[data-an-setting="sourceKind"]').select_option("buyout")
            expect(page.locator("[data-an-source-heading]")).to_contain_text("3")
            expect(page.locator(".an-table").last).to_contain_text("Отчёт: 77")
            page.locator('[data-an-setting="metric"]').select_option("returned_orders_pct")
            page.locator('[data-an-setting="sourceKind"]').select_option("history")
            target = page.locator('a[href*="sale_id="][href*="account_id=darashina"]')
            expect(target).to_have_count(1)
            details = browser.new_page(viewport={"width": 390, "height": 844})
            details.route("**/*", intercept)
            details.goto(urljoin(page.url, target.get_attribute("href")))
            expect(details.locator("[data-fin-focus]")).to_contain_text("R-1")
            expect(details.locator("[data-fin-focus]")).to_contain_text("Дарашина")
            details.locator("[data-fin-dismiss]").click()
            expect(details.locator("[data-fin-focus]")).to_have_count(0)
            assert "sale_id=" not in details.url
            details.close()
            page.locator('[data-an-setting="metric"]').select_option("orders_claim_pct")
            page.locator("[data-an-claim-links] summary").click()
            expect(page.locator("[data-an-claim-links]")).to_contain_text("Заказ нашли в ленте WB · 1")
            page.locator('[data-an-setting="sourceKind"]').select_option("claim")
            expect(page.locator(".an-table td").filter(has_text="Лента заказов WB")).to_have_count(1)
            page.locator('[data-an-setting="sourceKind"]').select_option("order")
            order_links = page.locator("a[href*='srid=']")
            expect(order_links).to_have_count(2)
            expect(page.locator("#content")).to_contain_text("Есть заявка")
            assert {parse_qs(urlsplit(link.get_attribute("href")).query)["account_id"][0]
                    for link in order_links.all()} == {"darashina", "zhelezoglo"}
            page.set_viewport_size({"width": 390, "height": 844})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.set_viewport_size({"width": 1280, "height": 800})
            page.locator('[data-analytics-tab="staff"]').click()
            expect(page.locator("[data-an-chat-credit]")).to_contain_text("вручную завершил")
            page.locator('[data-an-setting="kind"]').select_option("chat")
            page.locator('[data-an-setting="metric"]').select_option("chat_participations")
            page.locator('[data-an-setting="measure"]').select_option("participation")
            expect(page.locator(".an-table td").filter(has_text="Менеджер 1, Менеджер 2")).to_have_count(1)
            page.locator('[data-an-setting="measure"]').select_option("completion")
            expect(page.locator(".an-table td").filter(has_text="Сотрудник завершил отчёт")).to_have_count(1)
            expect(page.locator(".an-table td").filter(has_text="Менеджер 1, Менеджер 2")).to_have_count(0)
            expect(page.locator("[data-an-rate]")).to_have_text("—")
            expect(page.locator("[data-an-queue=baseline] strong")).to_have_text("1")
            page.locator("[data-an-queue=read]").click()
            expect(page.locator("[data-an-source-heading]")).to_be_focused()
            expect(page.locator('[data-an-setting="measure"]')).to_have_value("read")
            expect(page.locator(".an-table td").filter(has_text="Менеджер 1, Менеджер 2")).to_have_count(1)
            page.locator('[data-analytics-tab="overview"]').click()
            expect(area.get_by_label("Показатель")).to_have_value("claim_approved")

            # Hold the old server response until a newer filtered view has rendered.
            hold.update(path=OVERVIEW, period="week")
            period = page.get_by_label("Период", exact=True)
            with page.expect_request(lambda r: urlsplit(r.url).path == OVERVIEW
                                     and parse_qs(urlsplit(r.url).query).get("period") == ["week"]):
                period.select_option("week")
            page.wait_for_function("document.querySelector('[name=anchor]') !== null")
            period.select_option("custom")
            page.locator("input[name=from]").fill("2026-12-05")
            page.locator("input[name=to]").fill("2026-12-05")
            page.get_by_role("button", name="Применить").click()
            expect(page.locator("#sourceNote")).to_contain_text("05.12.2026")
            expect(area.get_by_label("Показатель")).to_have_value("claim_approved")
            expect(area.locator(".ov-value")).to_have_text("1")
            assert len(held) == 1
            route, stale = held.pop()
            route.fulfill(content_type="application/json", body=stale.content)
            page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
            expect(area.locator(".ov-value")).to_have_text("1")
            expect(area.locator(".ov-axis")).to_contain_text("05.12.2026")

            for width in (1440, 1280, 1024, 768, 390):
                page.set_viewport_size({"width": width, "height": 900})
                page.screenshot(path=str(tmp_path / f"analytics-{width}.png"), full_page=True)
                overflow = page.evaluate("[...document.querySelectorAll('body *')].filter(e => e.getBoundingClientRect().right > innerWidth + 1).map(e => e.className).slice(0,20)")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (width, overflow)

            page.set_viewport_size({"width": 390, "height": 844})
            page.locator('[data-analytics-tab="staff"]').click()
            expect(page.locator("[data-an-rate]")).to_have_text("50%")
            expect(page.locator("[data-an-queue-note]")).to_contain_text("только по очереди CRM")
            for group, count in {"opening":1,"entered":2,"repeated":1,"ending":1,"read":1,"unread":2}.items():
                expect(page.locator(f"[data-an-queue={group}] strong")).to_have_text(str(count))
            page.locator("[data-an-queue=repeated]").click()
            expect(page.locator('[data-an-setting="measure"]')).to_have_value("repeated")
            expect(page.locator(".an-table td").filter(has_text="снова стал непрочитанным")).to_have_count(1)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.locator('[data-analytics-tab="overview"]').click()
            choose("Вопросы", "question_pct")
            target = record("questions", "darashina", "question_id", "Q/one")
            def narrow_geometry():
                return page.evaluate("""() => ({
                    width: innerWidth, actual: document.documentElement.scrollWidth,
                    outside: [...document.querySelectorAll('body *')].map(e => [e.id || e.className || e.tagName,
                        Math.round(e.getBoundingClientRect().right)]).filter(x => x[1] > innerWidth + 1).slice(0,20)
                })""")
            geometry = narrow_geometry()
            assert target.bounding_box()["width"] <= 390
            target.click()
            expect(page).to_have_url(ORIGIN + "/workspace?section=questions&account_id=darashina&question_id=Q%2Fone")
            expect(page.locator("#content")).to_contain_text("Q/one")
            assert geometry["actual"] <= geometry["width"], geometry
            browser.close()
        assert not errors, errors
        assert not unexpected, unexpected
    finally:
        client.close()
        engine.dispose()
