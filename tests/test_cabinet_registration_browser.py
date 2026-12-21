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
from app.config import Settings
from app.database import Base
from app.models import Account, CabinetRegistration, InternalWbAccountBinding, User
from app.user_auth import AUTH_COOKIE, issue_session
from app.workspace_modules import get_workspace_db


def test_manager_registers_a_cabinet_without_a_token_or_switching_context(tmp_path, monkeypatch):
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
        for role in ("employee", "manager"):
            user = User(login=role, display_name=role, role=role, active=True, password_salt="-", password_hash="-")
            db.add(user)
            db.flush()
            cookies[role] = issue_session(db, user)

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
