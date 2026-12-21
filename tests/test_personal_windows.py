"""Per-employee cabinet selection and two-window handling on isolated synthetic records."""

import os
from urllib.parse import urlsplit
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import main, secret_store, services, workspace_modules
from app.config import Settings
from app.database import Base
from app.models import Account, CabinetRegistration, Chat, User
from app.negative_feedback import get_negative_db
from app.reporting import get_report_db
from app.user_auth import AUTH_COOKIE, issue_session


ORIGIN = "http://127.0.0.1:8167"
FIRST = "zhelezoglo"
SECOND = "wb_" + "a" * 32
PREFERENCES = "/api/auth/cabinets"


@pytest.fixture
def employees(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'personal-windows.db').as_posix()}"
    engine = create_engine(url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    with sessions.begin() as db:
        for number, (account, name, buyer) in enumerate(
            [(FIRST, "ИП Альфа", "Василиса"), (SECOND, "ИП Бета", "Николай")], 1
        ):
            db.add(Account(id=account, name=name, enabled=True, token_env=""))
            db.flush()
            db.add(Chat(id=number, account_id=account, wb_chat_id="shared-test-chat", buyer_name=buyer))
        db.add(CabinetRegistration(account_id=SECOND, supplier_id=str(UUID(hex="a" * 32))))

    def database():
        with sessions() as db:
            yield db

    settings = Settings(_env_file=None, database_url=url, active_accounts=FIRST, app_mode="live",
                        wb_token_zhelezoglo="", enable_internal_wb_capture=False, backup_enabled=False,
                        allow_send_messages=False)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "SessionLocal", sessions)
    monkeypatch.setattr(main, "auth_session_factory", sessions)
    monkeypatch.setattr(workspace_modules, "get_settings", lambda: settings)
    monkeypatch.setattr(secret_store, "STORE_DIR", tmp_path / "empty")
    monkeypatch.setattr(services, "load_token", lambda *_: None)
    for dep in (main.get_db, workspace_modules.get_workspace_db, get_negative_db, get_report_db):
        monkeypatch.setitem(main.app.dependency_overrides, dep, database)

    def employee(login):
        client = TestClient(main.app, base_url=ORIGIN)
        with sessions.begin() as db:
            person = User(login=login, display_name="Сотрудник", active=True, role="employee",
                          password_hash="-", password_salt="-")
            db.add(person)
            db.flush()
            token = issue_session(db, person)
        client.cookies.set(AUTH_COOKIE, token)
        assert client.get("/api/auth/me").json()["user"]["login"] == login
        return client

    first, second = employee("tester.one"), employee("tester.two")
    try:
        yield first, second
    finally:
        first.close()
        second.close()
        engine.dispose()


def test_employee_cabinet_selection_is_personal_and_validated(employees):
    one, two = employees

    def check(client, ids):
        response = client.get(PREFERENCES)
        assert response.status_code == 200
        data = response.json()
        assert data["visible_account_ids"] == ids
        assert {a["id"] for a in data["accounts"]} == {FIRST, SECOND}

    def put(client, ids, status=200):
        result = client.put(PREFERENCES, json={"visible_account_ids": ids})
        assert result.status_code == status
        if status == 200:
            assert result.json()["visible_account_ids"] == ids

    check(one, None)
    put(one, [SECOND])
    check(one, [SECOND])
    check(two, None)
    put(two, [FIRST])
    for invalid in ([], ["wb_" + "b" * 32], [FIRST, "unknown"], [SECOND, SECOND]):
        put(one, invalid, 422)
        check(one, [SECOND])
    check(two, [FIRST])
    put(one, None)
    check(one, None)
    check(two, [FIRST])


def test_open_other_cabinet_in_independent_window_and_reload(employees):
    # Allow typing in the synthetic UI only. POST is blocked by serve() and the backend.
    pw = pytest.importorskip("playwright.sync_api")
    client, _ = employees
    cookie = {"name": AUTH_COOKIE, "value": client.cookies.get(AUTH_COOKIE), "url": ORIGIN,
              "httpOnly": True, "sameSite": "Strict"}
    errors = []

    def serve(route):
        req, parts = route.request, urlsplit(route.request.url)
        if (parts.scheme, parts.netloc) != ("http", urlsplit(ORIGIN).netloc) or (
            req.method not in {"GET", "HEAD"} and not (req.method == "PUT" and parts.path == PREFERENCES)
        ):
            errors.append((req.method, parts.hostname, parts.path))
            return route.abort()
        client.cookies.clear()  # Every request, including the popup, must carry its own browser cookie.
        response = client.request(req.method, parts.path + "?" + parts.query, headers=req.all_headers(),
                                  content=req.post_data_buffer, follow_redirects=False)
        if response.status_code in (401, 403) or response.status_code >= 500:
            errors.append((parts.path, response.status_code))
        if parts.path == "/api/accounts" and response.status_code == 200:
            data = response.json()
            for account in data["accounts"]:
                account["can_send_messages"] = True
                account["message_mode"] = "enabled"
            return route.fulfill(json=data)
        headers = {k: v for k, v in response.headers.items() if k not in ("content-length", "content-encoding")}
        route.fulfill(status=response.status_code, headers=headers, body=response.content)

    def check(page, account, search):
        pw.expect(page.locator(f'[data-account-tab="{account}"]')).to_have_attribute("aria-selected", "true")
        pw.expect(page.locator("#searchInput")).to_have_value(search)
        pw.expect(page.locator("#buyerName")).to_have_text("Василиса" if account == FIRST else "Николай")

    with pw.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        context = browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block")
        context.set_default_timeout(7000)
        context.add_cookies([cookie])
        context.on("page", lambda page: page.on("pageerror", lambda error: errors.append(str(error))))
        context.route("**/*", serve)
        try:
            a = context.new_page()
            # Delay only the initial conversation list. An early manual choice must beat
            # a stored/direct settings tab and keep unsaved cabinet selections intact.
            a.add_init_script("""
                if (location.search.includes("settings=security")) {
                  const send = window.fetch;
                  const gate = new Promise(resolve => { window.finishChatLoad = resolve; });
                  window.fetch = async (...args) => {
                    if (String(args[0]).startsWith("/api/chats?")) await gate;
                    return send(...args);
                  };
                }
            """)
            a.goto(ORIGIN + "/?account_id=" + FIRST + "&settings=security")
            a.locator('#chatList[aria-busy="true"]').wait_for(state="attached")
            a.locator("#settingsButton").click()
            a.locator('[data-settings-tab="accounts"]').click()
            a.locator("#selectedAccounts").check()
            choice = a.locator(f'#accountOptions input[value="{SECOND}"]')
            choice.uncheck()
            a.evaluate("window.finishChatLoad()")
            a.wait_for_function("Boolean(state.accountPollTimer)")
            pw.expect(choice).to_be_visible()
            pw.expect(choice).not_to_be_checked()
            a.locator('[data-close="settingsModal"]').first.click()
            check(a, FIRST, "")
            a.locator("#messageInput").fill("Черновик первого ИП")
            a.locator("#searchInput").fill("Василиса")
            a.locator(f'[data-account-tab="{SECOND}"]').hover()
            with context.expect_page() as opened:
                a.locator(f'[data-cabinet-window="{SECOND}"]').click()
            b = opened.value
            assert b is not a
            check(b, SECOND, "")
            # Clearing the dedicated window's active cabinet must not erase
            # the main window's shared preference.
            b.evaluate("""() => {
                const prefix = 'wbcrm.scope.' + document.documentElement.dataset.crmUserScope + '.';
                const key = prefix + 'wbcrm.account';
                const before = window.localStorage.getItem(key);
                const store = WbCabinetPicker.storage(prefix);
                store.removeItem('wbcrm.account');
                if (window.localStorage.getItem(key) !== before) throw new Error('Other window preference erased');
                store.setItem('wbcrm.account', new URLSearchParams(location.search).get('account_id'));
            }""")
            pw.expect(b.locator("#messageInput")).to_have_value("")
            b.locator("#messageInput").fill("Черновик второго ИП")
            b.locator("#searchInput").fill("Николай")
            check(a, FIRST, "Василиса")
            b.reload()
            check(b, SECOND, "Николай")
            b.locator(f'[data-account-tab="{FIRST}"]').click()
            check(b, FIRST, "Василиса")
            b.reload()
            check(b, FIRST, "Василиса")
            b.locator(f'[data-account-tab="{SECOND}"]').click()
            check(b, SECOND, "Николай")
            a.reload()
            check(a, FIRST, "Василиса")
            check(b, SECOND, "Николай")
            pw.expect(a.locator("#messageInput")).to_have_value("Черновик первого ИП")
            pw.expect(b.locator("#messageInput")).to_have_value("Черновик второго ИП")
            a.locator("#settingsButton").click()
            a.locator('[data-settings-tab="accounts"]').click()
            a.locator("#selectedAccounts").check()
            a.locator(f'#accountOptions input[value="{SECOND}"]').uncheck()
            a.locator("#saveCabinetPreferences").click()
            pw.expect(a.locator("#cabinetPreferenceStatus")).to_contain_text("сохранены")
            a.locator('[data-close="settingsModal"]').first.click()
            pw.expect(a.locator("#cabinetTabs [data-account-tab]")).to_have_count(1)
            check(b, SECOND, "Николай")
            a.reload()
            check(a, FIRST, "Василиса")
            pw.expect(a.locator("#cabinetTabs [data-account-tab]")).to_have_count(1)
            b.close()
            a.locator(".cabinet-picker-trigger").click()
            with context.expect_page() as other:
                a.locator(f'#cabinetChoice [data-cabinet-window="{SECOND}"]').click()
            check(other.value, SECOND, "Николай")
            check(a, FIRST, "Василиса")
            assert len(context.pages) == 2
            a.goto(ORIGIN + "/workspace?section=questions")
            pw.expect(a.locator("#cabinetTabs [data-account-tab]")).to_have_count(1)
            pw.expect(a.locator(".personal-cabinet-link")).to_have_count(1)
            a.locator(".cabinet-picker-trigger").click()
            with context.expect_page() as opened_workspace:
                a.locator(f'#cabinetChoice [data-cabinet-window="{SECOND}"]').click()
            other_workspace = opened_workspace.value
            pw.expect(other_workspace.locator(f'[data-account-tab="{SECOND}"]')).to_have_attribute("aria-selected", "true")
            pw.expect(a.locator(f'[data-account-tab="{FIRST}"]')).to_have_attribute("aria-selected", "true")
            assert "section=questions" in other_workspace.url
            assert not errors
        finally:
            context.close()
            browser.close()
