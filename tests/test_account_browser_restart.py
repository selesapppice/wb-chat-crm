"""Two cabinet workspaces after a full Chromium process restart, isolated from WB."""
from urllib.parse import urlsplit
from uuid import uuid4

import os
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import main, services
from app.config import Settings
from app.database import Base
from app.models import Account, Chat, ChatSendReceipt, ManagerReport, ManagerReportOperation, ManagerReportRevision, Message, User
from app.reporting import get_report_db
from app.user_auth import AUTH_COOKIE, hash_password
from app.workspace_modules import get_workspace_db


def test_two_cabinets_restore_after_browser_is_closed(tmp_path, monkeypatch, two_synthetic_accounts):
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright

    origin = "http://127.0.0.1:8123"
    path = tmp_path / "demo.sqlite3"
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    first, second = "zhelezoglo", "darashina"
    labels = {first: "Первый", second: "Второй"}
    chosen = {first: 12, second: 22}
    drawer_tabs = {first: "photo", second: "review"}
    salt, hashed = hash_password("local-test-password")
    with sessions.begin() as db:
        db.add(User(login="worker", display_name="Сотрудник", role="employee",
                    password_salt=salt, password_hash=hashed, active=True))
        for index, (account, label) in enumerate(labels.items(), 1):
            db.add(Account(id=account, name=label, token_env="TEST", enabled=True))
            for number in (1, 2):
                db.add(Chat(account_id=account, id=index * 10 + number, wb_chat_id=f"shared-{number}",
                            buyer_name=f"{label} диалог {number}", is_demo=True))
        db.add(ManagerReport(id=9, account_id=first, chat_id=12, author_user_id=1, employee_name="Сотрудник", comment="Сохранённый отчёт"))
    def database():
        with sessions() as db:
            yield db
    for dependency in (main.get_db, get_report_db, get_workspace_db):
        monkeypatch.setitem(main.app.dependency_overrides, dependency, database)
    monkeypatch.setattr(main, "auth_session_factory", sessions)
    monkeypatch.setattr(main, "settings", Settings(_env_file=None, app_mode="demo", database_url=f"sqlite:///{path}"))
    monkeypatch.setattr(main, "account_token", lambda *_: "")
    monkeypatch.setattr(services, "account_token", lambda *_: "")
    unexpected, errors, writes, held = [], [], [], []
    pause = {"new_report": False}
    client = TestClient(main.app, base_url=origin)

    def intercept(route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc != urlsplit(origin).netloc:
            unexpected.append(url.hostname)
            return route.abort()
        if req.method not in {"GET", "HEAD"}:
            writes.append((req.method, url.path))
        # The browser's own cookie store is authoritative on both launches.
        client.cookies.clear()
        response = client.request(req.method, url.path + "?" + url.query, headers=req.all_headers(),
                                  content=req.post_data_buffer, follow_redirects=False)
        headers = dict(response.headers)
        headers.pop("content-length", None)
        if url.path == "/api/auth/login" and response.status_code == 200:
            headers["set-cookie"] = next(value for value in response.headers.get_list("set-cookie")
                                         if value.startswith(AUTH_COOKIE + "="))
        if pause["new_report"] and req.method == "POST" and url.path.endswith("/reports"):
            held.append((route, response.status_code, headers, response.content))
            return
        route.fulfill(status=response.status_code, headers=headers, body=response.content)

    profile = tmp_path / "browser-profile"
    def start(pw):
        context = pw.chromium.launch_persistent_context(profile, headless=True, executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"),
            viewport={"width":1440, "height":900}, service_workers="block")
        context.route("**/*", intercept)
        return context

    def open_page(context, path="/"):
        page = context.new_page()
        page.set_default_timeout(6000)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(origin + path)
        return page

    def fill_state(page, account):
        label, number = labels[account], chosen[account]
        page.locator("#searchInput").fill(label)
        expect(page.locator(f'[data-chat-id="{number}"]')).to_be_visible()
        page.locator(f'[data-chat-id="{number}"]').click()
        expect(page.locator("#buyerName")).to_have_text(f"{label} диалог 2")
        page.locator("#messageInput").fill(f"Черновик {label}")
        page.locator("#orderButton").click()
        page.locator(f'[data-order-tab="{drawer_tabs[account]}"]').click()
        expect(page.locator("#orderDrawer")).to_be_visible()

    def verify_state(page, account):
        label, number = labels[account], chosen[account]
        expect(page.locator(f'[data-account-tab="{account}"]')).to_have_attribute("aria-selected", "true")
        expect(page.locator("#searchInput")).to_have_value(label)
        expect(page.locator("#buyerName")).to_have_text(f"{label} диалог 2")
        expect(page.locator(f'[data-chat-id="{number}"]')).to_have_class(re.compile(r"\bactive\b"))
        expect(page.locator("#messageInput")).to_have_value(f"Черновик {label}")
        expect(page.locator("#orderDrawer")).to_be_visible()
        expect(page.locator("#orderSubtitle")).to_contain_text(f"{label} диалог 2")
        expect(page.locator(f'[data-order-panel="{drawer_tabs[account]}"]')).to_be_visible()

    try:
        with sync_playwright() as pw:
            context = start(pw)
            try:
                a = open_page(context, "/login")
                a.locator("#login").fill("worker")
                a.locator("#password").fill("local-test-password")
                with a.expect_response(lambda response: response.url.endswith("/api/auth/login")) as login:
                    a.locator("#authForm button").click()
                assert login.value.ok, login.value.text()
                a.wait_for_url(origin + "/")
                assert not errors, errors
                a.locator(f'[data-account-tab="{first}"]').click()
                b = open_page(context)
                expect(b.locator("#buyerName")).to_be_visible()
                fill_state(a, first)
                # The first order dialog stays open when the operator opens the other cabinet.
                b.locator(f'[data-account-tab="{second}"]').click()
                fill_state(b, second)
            finally:
                context.close()  # Closes the persistent browser process and flushes this profile.

            context = start(pw)
            try:
                page = open_page(context)
                expect(page.locator("html")).to_have_attribute("data-crm-user-scope", "user-1")
                expect(page.locator("[data-account-tab]")).to_have_count(2)
                verify_state(page, second)
                # Exercise a programmatic cabinet transition with the drawer still open.
                await_switch = "account => switchAccount(account, false)"
                page.evaluate(await_switch, first)
                verify_state(page, first)
                page.evaluate(await_switch, second)
                verify_state(page, second)
                page.locator('[data-close="orderDrawer"]').first.click()
                page.reload()
                expect(page.locator("#buyerName")).to_have_text("Второй диалог 2")
                expect(page.locator("#orderDrawer")).to_be_hidden()
                page.locator(f'[data-close-cabinet="{first}"]').click()
                expect(page.locator("[data-account-tab]")).to_have_count(1)
                page.locator(".cabinet-picker-trigger").click()
                page.locator(f'#cabinetChoice input[value="{first}"]').check()
                page.locator('#cabinetChoice button[type="submit"]').click()
                page.locator(f'[data-account-tab="{first}"]').click()
                verify_state(page, first)
                page.evaluate("openChat(11)")
                expect(page.locator("#buyerName")).to_have_text("Первый диалог 1")
                expect(page.locator("#orderDrawer")).to_be_hidden()
                page.locator('[data-chat-id="12"]').click()
                verify_state(page, first)
                page.keyboard.press("Escape")
                page.reload()
                expect(page.locator("#buyerName")).to_have_text("Первый диалог 2")
                expect(page.locator("#orderDrawer")).to_be_hidden()
                page.locator("#orderButton").click()
                expect(page.locator("#orderDrawer")).to_be_visible()
                page.locator("#orderDrawer").click(position={"x": 4, "y": 4})
                page.reload()
                expect(page.locator("#buyerName")).to_have_text("Первый диалог 2")
                expect(page.locator("#orderDrawer")).to_be_hidden()
                # Both test accounts deliberately use the same WB chat ID.
                wrong = {"text":"Тест", "request_id":str(uuid4()), "account_id":second, "wb_chat_id":"shared-2"}
                urls = [f"/api/chats/{chosen[first]}?account_id={second}",
                        f"/api/chats/{chosen[first]}/send-intent?account_id={second}&wb_chat_id=shared-2"]
                codes = page.evaluate("""async ([urls, chat, input]) => [
                  (await fetch(urls[0])).status, (await fetch(urls[1])).status,
                  (await fetch('/api/chats/'+chat+'/messages', {method:'POST',
                    headers:{'Content-Type':'application/json'},body:JSON.stringify(input)})).status
                ]""", [urls, chosen[first], wrong])
                assert codes == [404, 409, 409]
                with sessions() as db:
                    assert db.scalar(select(func.count()).select_from(Message)) == 0
                    assert db.scalar(select(func.count()).select_from(ChatSendReceipt)) == 0
                assert not unexpected and not errors
                # A restored local PK may now belong to another WB chat.
                page.locator("#orderButton").click()
                expect(page.locator("#orderDrawer")).to_be_visible()
                with sessions.begin() as db:
                    db.get(Chat, chosen[first]).wb_chat_id = "reassigned"
                page.reload()
                expect(page.locator("#buyerName")).to_have_text("Первый диалог 2")
                expect(page.locator("#orderDrawer")).to_be_hidden()
                page.locator("#reportButton").click()
                expect(page.locator("#reportForm")).to_be_visible()
                expect(page.locator('#reportForm [name="comment"]')).to_have_value("Сохранённый отчёт")
                page.evaluate(await_switch, second)
                expect(page.locator("#chatConsultantHint")).to_have_text("Подготовить черновик")
                expect(page.locator("#chatConsultantHint")).to_be_hidden()
                page.get_by_role("button", name="Консультант", exact=True).click()
                expect(page.locator("#askProductTitle")).to_have_text("Консультант")
                page.locator("#aiArticle").fill("12345")
                page.locator("#aiQuestion").fill("Какой размер у товара?")
                with sessions.begin() as db:
                    db.get(Chat, chosen[second]).unread = 1
                writes.clear()
            finally:
                context.close()

            context = start(pw)
            try:
                # The address itself may also have been restored by the browser.
                page = open_page(context, "/?account_id=darashina&chat_id=22")
                expect(page.locator("#askProductModal")).to_be_visible()
                expect(page.locator("#aiArticle")).to_have_value("12345")
                expect(page.locator("#aiQuestion")).to_have_value("Какой размер у товара?")
                page.keyboard.press("Escape")
                page.evaluate("account => switchAccount(account, false)", first)
                expect(page.locator("#reportForm")).to_be_visible()
                expect(page.locator('#reportForm [name="comment"]')).to_have_value("Сохранённый отчёт")
                expect(page.locator('#reportForm [name="comment"]')).to_be_enabled()
                assert not writes, writes
                with sessions() as db:
                    assert db.scalar(select(func.count()).select_from(ManagerReport)) == 1
                    assert db.scalar(select(func.count()).select_from(ManagerReportOperation)) == 0
                    assert db.scalar(select(func.count()).select_from(ManagerReportRevision)) == 0
                page.locator('[data-close="reportModal"]').click()
                page.locator("#settingsButton").click()
                page.locator('[data-settings-tab="workspace"]').click()
                page.reload()
                expect(page.locator('[data-settings-panel="workspace"]')).to_be_visible()
                page.locator('[data-close="settingsModal"]').first.click()
                page.reload()
                expect(page.locator("#buyerName")).to_be_visible()
                expect(page.locator("#settingsModal")).to_be_hidden()
                expect(page.locator("#reportModal")).to_be_hidden()
                assert not writes, writes
                # An explicit creation is allowed. Delay its response until a different cabinet's report has opened.
                page.evaluate("account => switchAccount(account, false)", second)
                expect(page.locator("#askProductModal")).to_be_hidden()
                pause["new_report"] = True
                page.get_by_role("button", name="Создать отчёт", exact=True).click()
                for _ in range(50):
                    if held:
                        break
                    page.wait_for_timeout(20)
                assert len(held) == 1
                page.evaluate("account => switchAccount(account, false)", first)
                page.locator("#reportButton").click()
                expect(page.locator('#reportForm [name="comment"]')).to_have_value("Сохранённый отчёт")
                route, status, headers, content = held.pop()
                route.fulfill(status=status, headers=headers, body=content)
                page.wait_for_timeout(200)
                expect(page.locator('#reportForm [name="comment"]')).to_have_value("Сохранённый отчёт")
                expect(page.locator('#reportForm [name="comment"]')).to_be_enabled()
                assert writes == [("POST", "/api/chats/22/reports")]
                assert not errors and not unexpected
            finally:
                context.close()
    finally:
        client.close()
        engine.dispose()
