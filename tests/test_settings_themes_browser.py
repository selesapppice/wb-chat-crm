"""Check theme permissions, saved preferences and demo chat visibility in the browser."""

import os
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from app import main
from app.models import Account, Chat, Message
from app.user_auth import AUTH_COOKIE
from test_personal_windows import FIRST, SECOND, ORIGIN
import test_personal_windows

employees = test_personal_windows.employees


def test_theme_permissions_and_saved_preferences(employees, sign_in_pilot):
    client, other_client = employees
    employee_cookie = {"name": AUTH_COOKIE, "value": client.cookies.get(AUTH_COOKIE),
                       "url": ORIGIN, "httpOnly": True, "sameSite": "Strict"}
    owner_cookie = sign_in_pilot(client, main.SessionLocal, role="owner")
    with main.SessionLocal.begin() as db:
        db.get(Account, FIRST).name = "Мастерская «Тёплый свет» — освещение и декор для дома"
        db.get(Account, SECOND).name = "Магазин «Летняя веранда»"
        chat = db.get(Chat, 1)
        chat.buyer_name = "Александра Константиновна Новгородцева"
        chat.preview = "Когда поступит новая партия? " * 20
        chat.unread = 2
        db.add(Message(account_id=FIRST, chat_id=1, wb_event_id="theme-message", sender="client",
                       text="Когда поступит новая партия? " * 50))
    errors, unexpected = [], []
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

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        context = browser.new_context(viewport={"width": 1366, "height": 768}, service_workers="block")
        context.set_default_timeout(7000)
        context.add_cookies([employee_cookie])
        context.route("**/*", serve)
        page = context.new_page()
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(f"{ORIGIN}/?account_id={FIRST}")
        expect(page.locator("#buyerName")).to_contain_text("Александра Константиновна")

        def settings():
            if not page.locator("#settingsModal").is_visible():
                page.locator("#settingsButton").click()
            page.locator('[data-settings-tab="appearance"]').click()

        def close_settings():
            page.locator('[data-close="settingsModal"]').first.click()
            expect(page.locator("#settingsModal")).to_be_hidden()

        settings()
        expect(page.locator("#developerThemes")).to_be_hidden()
        page.locator('[data-theme-choice="dark"]').click()
        close_settings()
        page.reload()
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")

        settings()
        # A forced click on the hidden theme must still respect the employee's role.
        expect(page.locator("#developerPassword, #unlockDeveloper, #lockDeveloper")).to_have_count(0)
        expect(page.locator("html")).to_have_attribute("data-owner-themes", "no")
        expect(page.locator("#developerThemes")).to_be_hidden()
        page.locator('[data-theme-choice="dota"]').dispatch_event("click")
        expect(page.locator("#toast")).to_contain_text("только владельцу CRM")
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        context.add_cookies([owner_cookie])
        page.reload()
        expect(page.locator("html")).to_have_attribute("data-owner-themes", "yes")
        settings()
        expect(page.locator("#developerThemes")).to_be_visible()
        for theme in ("dota", "elden"):
            page.locator('[data-theme-choice="' + theme + '"]').click()
            expect(page.locator("html")).to_have_attribute("data-theme", theme)
            close_settings()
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
        close_settings()
        failures["logout"] = False
        page.locator("#crmLogout").click()
        page.wait_for_url(ORIGIN + "/login")
        context.add_cookies([employee_cookie])
        page.goto(ORIGIN + "/")
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        settings()
        expect(page.locator("#developerThemes")).to_be_hidden()
        page.locator('[data-theme-choice="light"]').click()
        close_settings()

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

        page.locator('[data-settings-tab="appearance"]').click()
        page.locator('[data-theme-choice="dark"]').click()
        close_settings()
        page.goto(ORIGIN + "/workspace?section=questions")
        expect(page.locator("#pageTitle")).to_have_text("Вопросы")
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        for section in ("reviews", "returns", "orders", "reports", "analytics"):
            page.goto(ORIGIN + "/workspace?section=" + section)
            expect(page.locator("html")).to_have_attribute("data-theme", "dark")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.goto(ORIGIN + "/")
        expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        colleague = browser.new_context(viewport={"width": 1366, "height": 768}, service_workers="block")
        colleague.add_cookies([{"name": AUTH_COOKIE, "value": other_client.cookies.get(AUTH_COOKIE),
                               "url": ORIGIN, "httpOnly": True, "sameSite": "Strict"}])
        colleague.route("**/*", serve)
        colleague_page = colleague.new_page()
        colleague_page.goto(ORIGIN + "/")
        expect(colleague_page.locator("html")).to_have_attribute("data-theme", "light")
        colleague.close()
        page.evaluate("""() => {
          const card = {review:{status_label:'none', status_code:'other',status_source:'internal',
            lookup:'matched', feedback_id:'synthetic-review', status_explicit:true,status_raw:'none',
            text:'Упаковка помята, товар цел.'},case_context:{review_rating:3},return:{}};
          state.activeChat.case_card = card;
          document.getElementById('orderDrawer').classList.remove('hidden');
          showOrderTab('review');
          renderCaseTabs(state.activeChat, card);
        }""")
        expect(page.locator("#drawerReviewStatus")).to_have_text("Статус не определён")
        expect(page.locator("#drawerReviewStatus")).to_be_visible()
        with main.SessionLocal.begin() as db:
            db.add(Chat(id=3, account_id=FIRST, wb_chat_id="legacy-demo", is_demo=True,
                        buyer_name="Старая демозапись", preview="Это синтетический старый демочат", unread=5))
        page.goto(ORIGIN + "/")
        expect(page.locator('[data-chat-id="3"]')).to_have_count(0)
        assert page.evaluate("async () => (await fetch('/api/chats/3')).status") == 404
        live = page.evaluate("""async account => {
          const list = await (await fetch('/api/chats?account_id=' + account)).json();
          const accounts = await (await fetch('/api/accounts')).json();
          return {
            mode: accounts.accounts.find(a => a.id === account).mode,
            demo_in_list: list.chats.some(c => c.id === 3 && c.is_demo)
          };
        }""", FIRST)
        assert live == {"mode": "live", "demo_in_list": False}
        assert not errors
        assert not unexpected
        context.close()
        browser.close()
