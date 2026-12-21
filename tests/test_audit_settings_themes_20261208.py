"""Audit-only reproducer. Production app unchanged; synthetic DB and local intercepted requests."""
import json
import os
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from app import main
from app.models import Account, Chat, Message
from app.user_auth import AUTH_COOKIE
from test_personal_windows import FIRST, SECOND, ORIGIN
import test_personal_windows

employees = test_personal_windows.employees


def test_audit_settings_themes(employees, sign_in_pilot, tmp_path):
    EVIDENCE = tmp_path / "evidence"
    client, other_client = employees
    employee_cookie = {"name": AUTH_COOKIE, "value": client.cookies.get(AUTH_COOKIE),
                       "url": ORIGIN, "httpOnly": True, "sameSite": "Strict"}
    owner_cookie = sign_in_pilot(client, main.SessionLocal, role="owner")
    with main.SessionLocal.begin() as db:
        db.get(Account, FIRST).name = "ИП Тестовый Б. Б. — тестовое длинное название кабинета"
        db.get(Account, SECOND).name = "ИП Учебный В. В. — тестовый кабинет"
        chat = db.get(Chat, 1)
        chat.buyer_name = "Тестовое длинное имя покупателя для проверки интерфейса"
        chat.preview = "Длинное синтетическое сообщение " * 20
        chat.unread = 2
        db.add(Message(account_id=FIRST, chat_id=1, wb_event_id="audit-theme-message", sender="client",
                       text="Длинное синтетическое сообщение " * 50))
    errors, unexpected, outcomes = [], [], {}
    failures = {"logout": False}

    def serve(route):
        req, parts = route.request, urlsplit(route.request.url)
        permitted = req.method in {"GET", "HEAD"} or parts.path in {
            "/api/auth/logout", "/api/auth/cabinets", "/api/chats/3/read"}
        if (parts.scheme, parts.netloc) != ("http", urlsplit(ORIGIN).netloc) or not permitted:
            unexpected.append((req.method, parts.hostname, parts.path))
            return route.abort()
        if parts.path == "/api/auth/logout" and failures["logout"]:
            return route.fulfill(status=503, json={"detail": "Тестовая ошибка закрытия сессии"})
        client.cookies.clear()
        response = client.request(req.method, parts.path + "?" + parts.query,
                                  headers=req.all_headers(), content=req.post_data_buffer, follow_redirects=False)
        headers = {k: v for k, v in response.headers.items() if k not in ("content-length", "content-encoding")}
        route.fulfill(status=response.status_code, headers=headers, body=response.content)

    EVIDENCE.mkdir(exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        context = browser.new_context(viewport={"width": 1366, "height": 768}, service_workers="block")
        context.set_default_timeout(7000)
        context.add_cookies([employee_cookie])
        context.route("**/*", serve)
        page = context.new_page()
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(ORIGIN + "/")
        expect(page.locator("#buyerName")).to_contain_text("Тестовое длинное")

        def settings():
            if not page.locator("#settingsModal").is_visible():
                page.locator("#settingsButton").click()
            page.locator('[data-settings-tab="appearance"]').click()

        def close_settings():
            page.locator('[data-close="settingsModal"]').first.click()

        def snapshot(name):
            page.screenshot(path=str(EVIDENCE / (name + ".png")), full_page=True)

        def palette():
            return page.evaluate("""() => ({theme:document.documentElement.dataset.theme || null,
              background:getComputedStyle(document.body).backgroundColor,
              color:getComputedStyle(document.body).color,
              horizontalOverflow:document.documentElement.scrollWidth > innerWidth,
              cabinets:Array.from(document.querySelectorAll('#cabinetTabs [role=tab]')).map(x => ({
                selected:x.getAttribute('aria-selected'),text:x.innerText,
                color:getComputedStyle(x).color,background:getComputedStyle(x).backgroundColor}))})""")

        settings()
        expect(page.locator("#developerThemes")).to_be_hidden()
        page.locator('[data-theme-choice="dark"]').click()
        close_settings()
        snapshot("settings-audit-dark-1366")
        outcomes["dark"] = palette()
        page.reload()
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        outcomes["dark_f5"] = True

        settings()
        # Experimental themes now require ownership, not a separate password.
        expect(page.locator("#developerPassword, #unlockDeveloper, #lockDeveloper")).to_have_count(0)
        expect(page.locator("html")).to_have_attribute("data-owner-themes", "no")
        expect(page.locator("#developerThemes")).to_be_hidden()
        page.locator('[data-theme-choice="dota"]').dispatch_event("click")
        expect(page.locator("#toast")).to_contain_text("только владельцу CRM")
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        outcomes["employee_experimental_rejected"] = True
        context.add_cookies([owner_cookie])
        page.reload()
        expect(page.locator("html")).to_have_attribute("data-owner-themes", "yes")
        settings()
        expect(page.locator("#developerThemes")).to_be_visible()
        for theme in ("dota", "elden"):
            page.locator('[data-theme-choice="' + theme + '"]').click()
            expect(page.locator("html")).to_have_attribute("data-theme", theme)
            close_settings()
            snapshot("settings-audit-" + theme + "-1366")
            outcomes[theme] = palette()
            page.reload()
            expect(page.locator("html")).to_have_attribute("data-theme", theme)
            settings()
        close_settings()
        failures["logout"] = True
        alerts = []

        def capture_alert(dialog):
            alerts.append(dialog.message)
            dialog.accept()

        page.once("dialog", capture_alert)
        with page.expect_response("**/api/auth/logout") as logout:
            page.locator("#crmLogout").click()
        assert logout.value.status == 503
        expect(page.locator("#crmLogout")).to_be_enabled()
        assert len(alerts) == 1 and "Не удалось выйти из CRM" in alerts[0]
        page.reload()
        settings()
        expect(page.locator("#developerThemes")).to_be_visible()
        expect(page.locator("html")).to_have_attribute("data-theme", "elden")
        outcomes["failed_logout_retains_owner_session"] = True
        snapshot("settings-audit-owner-after-failed-logout")
        close_settings()
        failures["logout"] = False
        page.locator("#crmLogout").click()
        page.wait_for_url(ORIGIN + "/login")
        context.add_cookies([employee_cookie])
        page.goto(ORIGIN + "/")
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        settings()
        expect(page.locator("#developerThemes")).to_be_hidden()
        outcomes["owner_themes_isolated_after_logout"] = True
        page.locator('[data-theme-choice="light"]').click()
        close_settings()
        snapshot("settings-audit-light-1366")
        outcomes["light"] = palette()

        settings()
        page.locator('[data-settings-tab="accounts"]').click()
        page.locator("#selectedAccounts").check()
        page.locator('#accountOptions input[value="' + SECOND + '"]').uncheck()
        page.locator("#saveCabinetPreferences").click()
        expect(page.locator("#cabinetPreferenceStatus")).to_contain_text("сохранены")
        close_settings()
        expect(page.locator("#cabinetTabs [role=tab]")).to_have_count(1)
        page.reload()
        expect(page.locator("#cabinetTabs [role=tab]")).to_have_count(1)
        settings()
        page.locator('[data-settings-tab="accounts"]').click()
        expect(page.locator('#accountOptions input[value="' + SECOND + '"]')).not_to_be_checked()
        outcomes["cabinet_selection_database_f5"] = True
        snapshot("settings-audit-cabinet-saved-f5")

        page.locator('[data-settings-tab="appearance"]').click()
        page.locator('[data-theme-choice="dark"]').click()
        close_settings()
        page.goto(ORIGIN + "/workspace?section=questions")
        expect(page.locator("#pageTitle")).to_have_text("Вопросы")
        outcomes["workspace_after_dark"] = palette()
        snapshot("settings-audit-workspace-after-dark")
        assert outcomes["workspace_after_dark"]["theme"] == "dark"
        for section in ("reviews", "returns", "orders", "reports", "analytics"):
            page.goto(ORIGIN + "/workspace?section=" + section)
            expect(page.locator("html")).to_have_attribute("data-theme", "dark")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.goto(ORIGIN + "/")
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        outcomes["dark_restored_on_return_to_chats"] = True
        colleague = browser.new_context(viewport={"width": 1366, "height": 768}, service_workers="block")
        colleague.add_cookies([{"name": AUTH_COOKIE, "value": other_client.cookies.get(AUTH_COOKIE),
                               "url": ORIGIN, "httpOnly": True, "sameSite": "Strict"}])
        colleague.route("**/*", serve)
        colleague_page = colleague.new_page()
        colleague_page.goto(ORIGIN + "/")
        expect(colleague_page.locator("html")).to_have_attribute("data-theme", "light")
        outcomes["second_employee_theme_not_shared"] = True
        colleague.close()
        page.evaluate("""() => {
          const card = {review:{status_label:'none', status_code:'other',status_source:'internal',
            lookup:'matched', feedback_id:'synthetic-review', status_explicit:true,status_raw:'none',
            text:'Синтетический отзыв для аудита'},case_context:{review_rating:3},return:{}};
          state.activeChat.case_card = card;
          document.getElementById('orderDrawer').classList.remove('hidden');
          showOrderTab('review');
          renderCaseTabs(state.activeChat, card);
        }""")
        expect(page.locator("#drawerReviewStatus")).to_have_text("Статус не определён")
        expect(page.locator("#drawerReviewStatus")).to_be_visible()
        snapshot("settings-audit-drawer-raw-none-status")
        outcomes["raw_none_visible_as_review_status"] = True
        with main.SessionLocal.begin() as db:
            db.add(Chat(id=3, account_id=FIRST, wb_chat_id="legacy-demo-audit", is_demo=True,
                        buyer_name="Старая демозапись", preview="Это синтетический старый демочат", unread=5))
        page.goto(ORIGIN + "/")
        expect(page.locator('[data-chat-id="3"]')).to_have_count(0)
        assert page.evaluate("async () => (await fetch('/api/chats/3')).status") == 404
        outcomes["legacy_demo_in_live"] = page.evaluate("""async () => {
          const list = await (await fetch('/api/chats?account_id=zhelezoglo')).json();
          const accounts = await (await fetch('/api/accounts')).json();
          const acc = accounts.accounts.find(a => a.id === 'zhelezoglo');
          return {mode:acc.mode,account_count:acc.chat_count,account_unread:acc.unread_count,
            list_total:list.total,list_counts:list.counts,
            demo_in_list:list.chats.some(c => c.id===3 && c.is_demo),
            selected_demo:state.activeChat.is_demo,
            visible_mode_label:document.getElementById('modePill')?.innerText || null};
        }""")
        assert not outcomes["legacy_demo_in_live"]["demo_in_list"]
        assert outcomes["legacy_demo_in_live"]["mode"] == "live"
        snapshot("settings-audit-legacy-demo-visible-in-live")
        outcomes["page_errors"] = errors
        outcomes["blocked_unexpected_requests"] = unexpected
        (EVIDENCE / "SETTINGS_THEMES_BROWSER_20261208.json").write_text(json.dumps(outcomes, ensure_ascii=False, indent=2), encoding="utf-8")
        assert not errors
        assert not unexpected
        context.close()
        browser.close()
