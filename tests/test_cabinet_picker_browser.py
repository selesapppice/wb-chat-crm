"""Use the two real app shells and a synthetic read-only transport."""
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape


ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://cabinet-picker.test"


def test_header_selection_across_workspaces_and_users():
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright

    cabinets = [{"id": key, "name": label} for key, label in
                (("zhelezoglo", "Железогло"), ("darashina", "Дарашина"), ("chat-only", "Только чаты"))]
    from workspace_browser_fixture import signed_in_request
    env = Environment(loader=FileSystemLoader(ROOT / "app/templates"), autoescape=select_autoescape(("html",)))
    errors = []

    def serve(route):
        req, url = route.request, urlsplit(route.request.url)
        if url.hostname != "cabinet-picker.test" or req.method != "GET":
            errors.append((req.method, url.hostname, url.path))
            return route.abort()
        if url.path in ("/", "/workspace"):
            scope = "user-2" if parse_qs(url.query).get("scope") == ["other"] else "user-1"
            body = env.get_template("index.html" if url.path == "/" else "workspace.html").render(
                local_state_scope=scope, request=signed_in_request(scope), operation_types={}, url_for=lambda _, path: "/static/" + path)
            return route.fulfill(content_type="text/html; charset=utf-8", body=body)
        if url.path.startswith("/static/"):
            return route.fulfill(path=ROOT / "app/static" / Path(url.path).name)
        if url.path == "/favicon.ico":
            return route.fulfill(status=204)
        if url.path == "/api/accounts":
            return route.fulfill(json={"accounts": cabinets})
        if url.path == "/api/workspace/meta":
            return route.fulfill(json={"accounts": cabinets[:2], "sources": [], "mode": "demo"})
        if url.path == "/api/workspace/orders":
            return route.fulfill(json={"items": [], "official_items": [], "pages": 1, "page": 1,
                                       "feed_total": 0, "official_total": 0, "scope": ""})
        if url.path == "/api/chats":
            return route.fulfill(json={"chats": [], "total": 0})
        if url.path in ("/api/developer/status", "/api/workspace/analytics/overview") or url.path.startswith(("/api/reply-templates", "/api/account-state")):
            return route.fulfill(json={})
        errors.append(url.path)
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        context = browser.new_context(viewport={"width": 1240, "height": 850})
        context.route("**/*", serve)

        def page_at(path):
            page = context.new_page()
            page.set_default_timeout(5000)
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(ORIGIN + path)
            return page

        def pick(page):
            page.get_by_role("button", name="Выбрать кабинеты").click()
            return page.get_by_role("dialog", name="Выбор открытых кабинетов")

        def tabs(page):
            return page.locator("#cabinetTabs [role=tab]")

        chat = page_at("/")
        expect(tabs(chat)).to_have_count(3)
        chat.locator("#searchInput").fill("запрос чата")
        space = page_at("/workspace?section=orders")
        expect(tabs(space)).to_have_count(2)
        space.locator("#workspaceSearch").fill("поиск заказа")
        dialog = pick(space)
        dialog.get_by_role("searchbox").fill("ДАРА")
        expect(dialog.get_by_role("checkbox")).to_have_count(1)
        dialog.get_by_role("checkbox").uncheck()
        dialog.get_by_role("button", name="Отмена").click()
        expect(tabs(space)).to_have_count(2)
        expect(space.get_by_role("button", name="Выбрать кабинеты")).to_be_focused()
        dialog = pick(space)
        expect(dialog.get_by_role("checkbox", name="Дарашина")).to_be_checked()
        dialog.get_by_role("searchbox").fill("отсутствует")
        expect(dialog.get_by_role("status")).to_contain_text("Совпадений нет")
        space.keyboard.press("Escape")
        dialog = pick(space)
        for box in dialog.get_by_role("checkbox").all():
            box.uncheck()
        expect(dialog.get_by_role("button", name="Применить")).to_be_disabled()
        dialog.get_by_role("checkbox", name="Дарашина").check()
        dialog.get_by_role("button", name="Применить").click()
        expect(tabs(space)).to_have_count(1)
        expect(space.locator('[data-account-tab="darashina"]')).to_have_attribute("aria-selected", "true")
        expect(space.locator('[data-close-cabinet="darashina"]')).to_be_disabled()
        expect(space.locator("#workspaceSearch")).to_have_value("")
        expect(tabs(chat)).to_have_count(2)
        expect(chat.locator('[data-account-tab="chat-only"]')).to_be_visible()
        other = page_at("/?scope=other")
        expect(tabs(other)).to_have_count(3)

        dialog = pick(chat)
        dialog.get_by_role("checkbox", name="Железогло").check()
        dialog.get_by_role("button", name="Применить").click()
        expect(space.locator('[data-account-tab="darashina"]')).to_have_attribute("aria-selected", "true")
        space.locator('[data-account-tab="zhelezoglo"]').click()
        expect(space.locator("#workspaceSearch")).to_have_value("поиск заказа")
        chat.locator('[data-account-tab="darashina"]').focus()
        chat.keyboard.press("End")
        expect(chat.locator('[data-account-tab="zhelezoglo"]')).to_be_focused()
        expect(chat.locator("#searchInput")).to_have_value("запрос чата")

        space.locator('[data-section="analytics"]').click()
        expect(space.get_by_role("button", name="Выбрать кабинеты")).to_be_hidden()
        expect(space.locator(".cabinet-tabs-bar")).to_be_hidden()
        space.locator("#accountSelect").select_option("darashina")
        chat.locator('[data-close-cabinet="zhelezoglo"]').click()
        expect(space.locator("#pageTitle")).to_have_text("Аналитика")
        expect(space.locator("#accountSelect")).to_have_value("darashina")
        expect(tabs(other)).to_have_count(3)
        chat.reload()
        expect(tabs(chat)).to_have_count(2)
        chat.locator("#openCabinetButton").click()
        chat.locator('[data-open-cabinet="zhelezoglo"]').click()
        expect(chat.locator("#searchInput")).to_have_value("запрос чата")
        assert not errors
        browser.close()
