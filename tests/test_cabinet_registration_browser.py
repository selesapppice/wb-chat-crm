"""Register a cabinet through the real integration screen without contacting WB."""
from urllib.parse import urlsplit

import base64
import json
import os
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import main, secret_store, services, workspace_modules
from app.config import Settings, get_settings
from app.database import Base
from app.models import Account, CabinetRegistration, CrmOwner, InternalWbAccountBinding, User
from app.user_auth import AUTH_COOKIE, issue_session
from app.workspace_modules import get_workspace_db


def test_manager_registers_a_cabinet_without_a_token_or_switching_context(tmp_path, monkeypatch, owner_step_ready):
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright

    origin = "http://127.0.0.1:8137"
    url = f"sqlite:///{tmp_path / 'registration.sqlite3'}"
    engine = create_engine(url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    cookies = {}
    with sessions.begin() as db:
        db.add(Account(id="zhelezoglo", name="Первый кабинет", token_env="TEST", enabled=True))
        for role in ("employee", "manager", "deputy"):
            user = User(login=role, display_name=role, role="manager" if role == "deputy" else role,
                        active=True, password_salt="-", password_hash="-")
            db.add(user)
            db.flush()
            cookies[role] = issue_session(db, user)
            if role == "manager":  # The CRM owner; "deputy" is a manager account without ownership.
                db.add(CrmOwner(singleton=1, user_id=user.id, claimed_via="first_setup"))

    def database():
        with sessions() as db:
            yield db

    for dependency in (main.get_db, get_workspace_db):
        monkeypatch.setitem(main.app.dependency_overrides, dependency, database)
    monkeypatch.setattr(main, "auth_session_factory", sessions)
    settings = Settings(_env_file=None, app_mode="demo", database_url=url)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(workspace_modules, "get_settings", lambda: settings)
    monkeypatch.setattr(workspace_modules, "account_token", lambda *_: "")
    monkeypatch.setattr(main, "account_token", lambda *_: "")
    monkeypatch.setattr(services, "account_token", lambda *_: "")
    fixture_credentials = {}
    monkeypatch.setattr(services, "load_token", fixture_credentials.get)
    monkeypatch.setattr(secret_store, "STORE_DIR", tmp_path / "secrets")
    client = TestClient(main.app, base_url=origin)
    writes, errors = [], []

    def serve(route):
        req, parts = route.request, urlsplit(route.request.url)
        if parts.netloc != urlsplit(origin).netloc:
            errors.append(("external", parts.hostname))
            return route.abort()
        if req.method != "GET":
            writes.append((req.method, parts.path))
            registration = req.method == "POST" and parts.path == "/api/local-settings/cabinets"
            profile = req.method == "PUT" and parts.path.startswith("/api/local-settings/cabinets/") and parts.path.endswith("/adspower")
            if not (registration or profile):
                return route.abort()
        if parts.path == "/api/infrastructure/notice":
            return route.fulfill(json={"active_count": 0})
        client.cookies.clear()
        response = client.request(req.method, parts.path + "?" + parts.query, headers=req.all_headers(),
                                  content=req.post_data_buffer, follow_redirects=False)
        headers = dict(response.headers)
        headers.pop("content-length", None)
        route.fulfill(status=response.status_code, headers=headers, body=response.content)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        def signed(role):
            context = browser.new_context(viewport={"width": 1280, "height": 850})
            context.add_cookies([{"name": AUTH_COOKIE, "value": cookies[role], "url": origin}])
            context.route("**/*", serve)
            return context

        manager = signed("manager")
        def open_page(context, path):
            page = context.new_page()
            page.set_default_timeout(6500)
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(origin + path)
            return page

        space = open_page(manager, "/workspace?section=orders&account_id=zhelezoglo")
        page = open_page(manager, "/?settings=integrations")
        employee = open_page(signed("employee"), "/?settings=integrations")
        expect(employee.locator("[data-token-account]")).to_have_count(1)
        deputy = open_page(signed("deputy"), "/?settings=integrations")
        expect(deputy.locator("[data-token-account]")).to_have_count(1)
        expect(deputy.locator("#cabinetRegistrationForm")).to_have_count(0)
        expect(deputy.locator("[data-profile-form]")).to_have_count(0)
        deputy.context.close()
        original = page.locator('[data-account-tab="zhelezoglo"]')
        expect(original).to_have_attribute("aria-selected", "true")
        form = page.locator("#cabinetRegistrationForm")
        page.get_by_text("Добавить кабинет WB", exact=True).click()
        form.get_by_label("Название кабинета").fill("Тестовый продавец")
        sid = "3467b412-e182-4f69-9102-f3a556650482"
        form.get_by_label("SID продавца WB").fill("ошибка")
        form.get_by_role("button", name="Зарегистрировать кабинет").click()
        assert not writes
        form.get_by_label("SID продавца WB").fill(sid)
        form.get_by_role("button", name="Зарегистрировать кабинет").click()
        expect(page.locator("#cabinetRegistrationStatus")).to_contain_text("зарегистрирован")
        card = page.locator("[data-token-account]").filter(has_text="Тестовый продавец")
        expect(card.get_by_label("API-токен WB")).to_be_focused()
        expect(card).to_contain_text("API-токен не настроен")
        expect(card).to_contain_text("Привязка не подтверждена")
        expect(card.get_by_role("button", name="Обновить данные")).to_be_disabled()
        expect(employee.locator("[data-token-account]")).to_have_count(2)
        expect(original).to_have_attribute("aria-selected", "true")
        expect(space.get_by_role("tab", name="Тестовый продавец", exact=False)).to_be_visible()
        expect(space.locator('[data-account-tab="zhelezoglo"]')).to_have_attribute("aria-selected", "true")
        assert "Тестовый продавец" in space.locator("#accountSelect option").all_text_contents()

        def editor(tab):
            article = tab.locator("[data-token-account]").filter(has_text="Тестовый продавец")
            article.locator(".adspower-profile summary").click()
            return article.locator("[data-profile-form]")

        concurrent = open_page(manager, "/?settings=integrations")
        old = editor(concurrent)
        change = editor(page)
        bridge_id = card.get_by_label("ID кабинета для запуска моста")
        expected_id = "wb_" + sid.replace("-", "")
        expect(bridge_id).to_have_value(expected_id)
        expect(bridge_id).not_to_be_editable()
        # Capture the requested text in this isolated page, leaving the computer clipboard alone.
        page.evaluate("""Object.defineProperty(navigator, 'clipboard', {
            value: {writeText: async value => {window.copiedId = value}}
        })""")
        card.get_by_role("button", name="Скопировать ID").click()
        expect(card.locator("[data-copy-status]")).to_have_text("ID кабинета скопирован.")
        assert page.evaluate("window.copiedId") == expected_id
        page.evaluate("() => { navigator.clipboard.writeText = async () => {throw new Error('blocked')} }")
        card.get_by_role("button", name="Скопировать ID").click()
        expect(card.locator("[data-copy-status]")).to_contain_text("Ctrl+C")
        assert bridge_id.evaluate("node => node.value.slice(node.selectionStart, node.selectionEnd)") == expected_id
        expect(change.get_by_label("Название продавца в WB")).to_have_value("Тестовый продавец")
        change.get_by_label("ID профиля AdsPower").fill("demo-profile_7")
        change.get_by_label("Название продавца в WB").fill("Тестовое юрлицо")
        change.get_by_role("button").click()
        expect(change.get_by_role("status")).to_have_text("Настройка профиля сохранена.")
        expect(card.locator("[data-profile-state]")).to_have_text("Указан в CRM")
        expect(card).to_contain_text("Привязка не подтверждена")
        old.get_by_label("ID профиля AdsPower").fill("another_demo")
        old.get_by_role("button").click()
        expect(old.get_by_role("status")).to_contain_text("Показаны сохранённые значения")
        expect(old.get_by_label("ID профиля AdsPower")).to_have_value("demo-profile_7")
        expect(old.get_by_label("Название продавца в WB")).to_have_value("Тестовое юрлицо")

        employee.reload()
        expect(employee.locator("[data-token-account]")).to_have_count(2)
        expect(employee.get_by_text("Добавить кабинет WB", exact=True)).to_have_count(0)
        expect(employee.locator(".api-token-input")).to_have_count(0)
        expect(employee.locator("[data-profile-form]")).to_have_count(0)
        expect(employee.locator("[data-bridge-account], [data-copy-bridge-account]")).to_have_count(0)
        expect(employee.locator("[data-token-account]").filter(has_text="Тестовый продавец").locator("[data-profile-state]")).to_have_text("Указан в CRM")
        old.get_by_label("ID профиля AdsPower").fill("")
        old.get_by_role("button").click()
        expect(old.get_by_role("status")).to_have_text("Настройка профиля снята.")
        claims = base64.urlsafe_b64encode(json.dumps({"sid": sid, "exp": 1}).encode()).decode().rstrip("=")
        fixture_credentials[card.get_attribute("data-token-account")] = "fixture." + claims + ".offline"
        page.reload()
        expect(card).to_contain_text("Срок API-токена истёк")
        expect(card.get_by_role("button", name="Заменить токен")).to_be_visible()
        expect(card.get_by_role("button", name="Обновить данные")).to_be_disabled()
        expect(card.get_by_label("API-токен WB")).to_be_empty()
        with sessions() as db:
            assert db.scalar(select(func.count()).select_from(CabinetRegistration)) == 1
            assert db.scalar(select(func.count()).select_from(InternalWbAccountBinding)) == 0
        assert [method for method, _ in writes] == ["POST", "PUT", "PUT", "PUT"] and not errors
        browser.close()
    engine.dispose()


def test_manager_controls_server_actions_per_cabinet_in_browser(tmp_path, monkeypatch, owner_step_ready):
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright

    origin = "http://127.0.0.1:8137"
    url = f"sqlite:///{tmp_path / 'permissions.sqlite3'}"
    engine = create_engine(url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    cookies = {}
    with sessions.begin() as db:
        db.add_all([Account(id="zhelezoglo", name="Первый", token_env="A"),
                    Account(id="darashina", name="Второй", token_env="B")])
        for role in ("employee", "manager", "deputy"):
            user = User(login=role, display_name=role, role="manager" if role == "deputy" else role,
                        active=True, password_salt="-", password_hash="-")
            db.add(user)
            db.flush()
            cookies[role] = issue_session(db, user)
            if role == "manager":  # The CRM owner; "deputy" is a manager account without ownership.
                db.add(CrmOwner(singleton=1, user_id=user.id, claimed_via="first_setup"))

    def database():
        with sessions() as db:
            yield db

    for dependency in (main.get_db, get_workspace_db):
        monkeypatch.setitem(main.app.dependency_overrides, dependency, database)
    settings = Settings(_env_file=None, app_mode="demo", database_url=url, public_origin="https://crm.example.test")
    monkeypatch.setattr(get_settings(), "public_origin", settings.public_origin)
    monkeypatch.setattr(main, "auth_session_factory", sessions)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(workspace_modules, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "account_token", lambda *_: "")
    monkeypatch.setattr(services, "account_token", lambda *_: "")
    client = TestClient(main.app, base_url=origin)
    writes, errors = [], []

    def serve(route):
        req, parts = route.request, urlsplit(route.request.url)
        if parts.netloc != urlsplit(origin).netloc:
            errors.append(("external", parts.hostname))
            return route.abort()
        if req.method != "GET":
            writes.append((req.method, parts.path))
            if not (req.method == "PUT" and "/write-permissions/" in parts.path):
                return route.abort()
        if parts.path == "/api/infrastructure/notice":
            return route.fulfill(json={"active_count": 0})
        client.cookies.clear()
        response = client.request(req.method, parts.path + "?" + parts.query, headers=req.all_headers(),
                                  content=req.post_data_buffer, follow_redirects=False)
        headers = dict(response.headers)
        headers.pop("content-length", None)
        route.fulfill(status=response.status_code, headers=headers, body=response.content)

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
            def open_page(role, viewport):
                context = browser.new_context(viewport=viewport)
                context.add_cookies([{"name": AUTH_COOKIE, "value": cookies[role], "url": origin}])
                context.route("**/*", serve)
                page = context.new_page()
                page.set_default_timeout(6500)
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.goto(origin + "/?settings=integrations")
                return page

            manager = open_page("manager", {"width": 1280, "height": 850})
            mobile = open_page("manager", {"width": 390, "height": 844})
            employee = open_page("employee", {"width": 1280, "height": 850})
            expect(employee.locator("[data-write-permissions]")).to_have_count(0)
            deputy = open_page("deputy", {"width": 1280, "height": 850})
            expect(deputy.locator("[data-token-account]")).to_have_count(2)
            expect(deputy.locator("[data-write-permissions]")).to_have_count(0)
            deputy.context.close()
            def section(page, account):
                panel = page.locator(f'[data-token-account="{account}"] [data-write-permissions]')
                panel.locator("summary").click()
                expect(panel.locator("[data-write-kind]")).to_have_count(4)
                return panel

            first = section(manager, "zhelezoglo")
            stale = section(mobile, "zhelezoglo")
            other = section(manager, "darashina")
            expect(first).to_contain_text("общий флаг: выключен")
            manager.once("dialog", lambda dialog: dialog.dismiss())
            first.locator('[data-write-kind="chat"]').click()
            assert not writes
            manager.once("dialog", lambda dialog: dialog.accept())
            first.locator('[data-write-kind="chat"]').click()
            expect(first.locator('[data-write-kind="chat"]')).to_have_text("Выключить")
            expect(other.locator('[data-write-kind="chat"]')).to_have_text("Разрешить")
            expect(first.locator('[data-write-kind="review"]')).to_have_text("Разрешить")
            mobile.once("dialog", lambda dialog: dialog.accept())
            stale.locator('[data-write-kind="chat"]').click()
            expect(stale.locator("[data-write-message]")).to_contain_text("текущее состояние")
            expect(stale.locator('[data-write-kind="chat"]')).to_have_text("Выключить")
            stale.locator('[data-write-kind="chat"]').click()
            expect(stale.locator('[data-write-kind="chat"]')).to_have_text("Разрешить")
            for page in (mobile, manager):
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert len(writes) == 3 and not errors
            browser.close()
    finally:
        client.close()
        engine.dispose()
