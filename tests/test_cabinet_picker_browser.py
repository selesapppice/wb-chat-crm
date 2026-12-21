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

    cabinets = [{"id": key, "name": label, "unread_count": 37355 if key == "zhelezoglo" else 0} for key, label in
                (("zhelezoglo", "ИП Тестовый Б. Б. — длинное тестовое название"),
                 ("darashina", "Демо"), ("chat-only", "Только чаты"))]
    cabinets[1]["sync_age_seconds"] = 361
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
                local_state_scope=scope, request=signed_in_request(scope),
                allowed={"chats", "questions", "reviews", "returns", "orders", "reports", "analytics"},
                operations_access=False,
                team_link=False, operation_types={}, url_for=lambda _, path: "/static/" + path)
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

        def header_metrics(page):
            return page.evaluate("""() => {
              const head = document.querySelector(".cabinet-global-head");
              const topbar = head.querySelector(":scope > .topbar");
              const strip = head.querySelector(".cabinet-tabs-bar");
              const title = head.querySelector(".breadcrumb h1, .breadcrumb strong");
              const box = element => {
                const rect = element.getBoundingClientRect();
                return {y: rect.y, height: rect.height};
              };
              return {
                head: box(head),
                topbar: box(topbar),
                strip: box(strip),
                picker: box(head.querySelector(".cabinet-picker-trigger")),
                tab: box(head.querySelector(".cabinet-tab")),
                title: {
                  ...box(title),
                  fontSize: getComputedStyle(title).fontSize,
                  fontWeight: getComputedStyle(title).fontWeight
                }
              };
            }""")

        chat = page_at("/")
        expect(tabs(chat)).to_have_count(3)
        expect(chat.locator('[data-account-tab="darashina"] .cabinet-tab-stale')).to_be_visible()
        chat.keyboard.press("Alt+2")
        expect(chat.locator('[data-account-tab="darashina"]')).to_have_attribute("aria-selected", "true")
        chat.keyboard.press("Alt+1")
        expect(chat.locator('[data-account-tab="zhelezoglo"]')).to_have_attribute("aria-selected", "true")
        chat.locator("#searchInput").fill("запрос чата")
        space = page_at("/workspace?section=orders")
        expect(tabs(space)).to_have_count(2)
        for page in (chat, space):
            for width in (1240, 390):
                page.set_viewport_size({"width": width, "height": 850})
                metrics = header_metrics(page)
                expected_topbar = 54  # The non-owner toolbar has a single row at every width.
                assert metrics["topbar"]["height"] == expected_topbar
                assert metrics["strip"]["height"] == 67
                assert metrics["head"]["height"] == expected_topbar + 67
                assert metrics["picker"]["height"] == 36
                assert metrics["tab"]["height"] == 48
                assert metrics["title"]["fontSize"] == ("14px" if width <= 760 else "16px")
                assert metrics["title"]["fontWeight"] == "700"
                assert metrics["strip"]["y"] == metrics["topbar"]["y"] + expected_topbar
                tab = page.locator('[data-account-tab="zhelezoglo"]')
                assert tab.bounding_box()["width"] <= (260 if width == 390 else 295)
                assert tab.evaluate("(element) => element.scrollWidth <= element.clientWidth")
                counter = page.locator('[data-account-tab="zhelezoglo"] .cabinet-tab-count')
                expect(counter).to_have_text("37355")
                assert counter.evaluate("(element) => element.scrollWidth <= element.clientWidth")
                count_box = counter.bounding_box()
                window_box = page.locator('#cabinetTabs [data-cabinet-window="zhelezoglo"]').bounding_box()
                assert count_box["x"] + count_box["width"] <= window_box["x"]
            page.set_viewport_size({"width": 1240, "height": 850})
        space.locator("#workspaceSearch").fill("поиск заказа")
        dialog = pick(space)
        # Exercise case-insensitive partial matching against the synthetic cabinet name.
        dialog.get_by_role("searchbox").fill(cabinets[1]["name"][:3].upper())
        expect(dialog.get_by_role("checkbox")).to_have_count(1)
        dialog.get_by_role("checkbox", name=cabinets[1]["name"]).uncheck()
        dialog.get_by_role("button", name="Отмена").click()
        expect(tabs(space)).to_have_count(2)
        expect(space.get_by_role("button", name="Выбрать кабинеты")).to_be_focused()
        dialog = pick(space)
        expect(dialog.get_by_role("checkbox", name=cabinets[1]["name"])).to_be_checked()
        dialog.get_by_role("searchbox").fill("отсутствует")
        expect(dialog.get_by_role("status")).to_contain_text("Совпадений нет")
        space.keyboard.press("Escape")
        dialog = pick(space)
        for box in dialog.get_by_role("checkbox").all():
            box.uncheck()
        expect(dialog.get_by_role("button", name="Применить")).to_be_disabled()
        dialog.get_by_role("checkbox", name=cabinets[1]["name"]).check()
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
        dialog.get_by_role("checkbox", name=cabinets[0]["name"]).check()
        dialog.get_by_role("button", name="Применить").click()
        expect(space.locator('[data-account-tab="darashina"]')).to_have_attribute("aria-selected", "true")
        space.locator('[data-account-tab="zhelezoglo"]').click()
        expect(space.locator("#workspaceSearch")).to_have_value("поиск заказа")
        chat.locator('[data-account-tab="darashina"]').focus()
        chat.keyboard.press("End")
        expect(chat.locator('[data-account-tab="zhelezoglo"]')).to_be_focused()
        expect(chat.locator("#searchInput")).to_have_value("запрос чата")

        stable_header = header_metrics(space)
        space.locator('[data-section="analytics"]').click()
        expect(space.get_by_role("button", name="Выбрать кабинеты")).to_be_visible()
        expect(space.locator(".cabinet-tabs-bar")).to_be_hidden()
        assert header_metrics(space) == stable_header
        space.locator("#accountSelect").select_option("darashina")
        chat.locator('[data-close-cabinet="zhelezoglo"]').click()
        expect(space.locator("#pageTitle")).to_have_text("Аналитика")
        expect(space.locator("#accountSelect")).to_have_value("darashina")
        expect(tabs(other)).to_have_count(3)
        chat.reload()
        expect(tabs(chat)).to_have_count(2)
        expect(chat.locator("#openCabinetButton")).to_have_count(0)
        expect(space.locator("#openCabinetButton")).to_have_count(0)
        dialog = pick(chat)
        dialog.locator('input[value="zhelezoglo"]').check()
        dialog.get_by_role("button", name="Применить").click()
        chat.locator('[data-account-tab="zhelezoglo"]').click()
        expect(chat.locator("#searchInput")).to_have_value("запрос чата")
        assert not errors
        browser.close()


def test_shortcuts_and_inactive_cabinet_notification():
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright
    from workspace_browser_fixture import signed_in_request

    cabinets = [{"id": f"account-{n}", "name": f"Кабинет {n}", "unread_count": 0} for n in range(1, 5)]
    env = Environment(loader=FileSystemLoader(ROOT / "app/templates"), autoescape=select_autoescape(("html",)))
    errors = []

    def serve(route):
        req, url = route.request, urlsplit(route.request.url)
        if url.hostname != "cabinet-picker.test" or req.method != "GET":
            errors.append((req.method, url.hostname, url.path))
            return route.abort()
        if url.path == "/":
            body = env.get_template("index.html").render(
                local_state_scope="user-1", request=signed_in_request("user-1"), operation_types={},
                url_for=lambda _, path: "/static/" + path)
            return route.fulfill(content_type="text/html; charset=utf-8", body=body)
        if url.path.startswith("/static/"):
            return route.fulfill(path=ROOT / "app/static" / Path(url.path).name)
        if url.path == "/favicon.ico":
            return route.fulfill(status=204)
        if url.path == "/api/accounts":
            return route.fulfill(json={"accounts": cabinets})
        if url.path == "/api/chats":
            return route.fulfill(json={"chats": [], "total": 0})
        if url.path == "/api/developer/status" or url.path.startswith(("/api/reply-templates", "/api/account-state")):
            return route.fulfill(json={})
        errors.append(url.path)
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        context = browser.new_context()
        context.route("**/*", serve)
        context.add_init_script("""(() => {
          window.soundEvents = [];
          window.AudioContext = class {
            constructor() { this.state = "suspended"; this.currentTime = 0; this.destination = {}; }
            resume() { window.soundEvents.push("resume"); this.state = "running"; return Promise.resolve(); }
            createOscillator() {
              return {frequency: {}, connect: gain => gain,
                start: () => window.soundEvents.push("start:" + this.state), stop: () => {}};
            }
            createGain() {
              return {gain: {setValueAtTime() {}, exponentialRampToValueAtTime() {}}, connect() {}};
            }
          };
        })()""")
        page = context.new_page()
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(ORIGIN)
        expect(page.locator("#cabinetTabs [role=tab]")).to_have_count(4)
        page.evaluate("window.initialCabinetTab = document.querySelector('[data-account-tab=\"account-4\"]')")
        for number in (4, 3, 2, 1):
            page.keyboard.press(f"Alt+{number}")
            expect(page.locator(f'[data-account-tab="account-{number}"]')).to_have_attribute("aria-selected", "true")
            assert page.evaluate("window.initialCabinetTab === document.querySelector('[data-account-tab=\"account-4\"]')")
        cabinets[3]["unread_count"] = 1
        expect(page.locator('[data-account-tab="account-4"] .cabinet-tab-count')).to_have_text("1", timeout=8000)
        assert page.evaluate("window.initialCabinetTab === document.querySelector('[data-account-tab=\"account-4\"]')")
        expect(page).to_have_title("(1) Чаты поддержки")
        assert page.evaluate("window.soundEvents.includes('start:running')")
        page.evaluate("localStorage.setItem('wbcrm.sound', 'off')")
        starts = page.evaluate("window.soundEvents.filter(item => item.startsWith('start:')).length")
        cabinets[3]["unread_count"] = 2
        expect(page.locator('[data-account-tab="account-4"] .cabinet-tab-count')).to_have_text("2", timeout=8000)
        assert page.evaluate("window.soundEvents.filter(item => item.startsWith('start:')).length") == starts
        context.close()
        real = browser.new_context()
        real.route("**/*", serve)
        real.add_init_script("""(() => {
          window.realSoundStates = [];
          const original = AudioContext.prototype.createOscillator;
          AudioContext.prototype.createOscillator = function() {
            const node = original.call(this), start = node.start.bind(node), context = this;
            node.start = (...args) => { window.realSoundStates.push(context.state); return start(...args); };
            return node;
          };
        })()""")
        page = real.new_page()
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(ORIGIN)
        expect(page.locator("#cabinetTabs [role=tab]")).to_have_count(4)
        page.keyboard.press("Alt+4")
        expect(page.locator('[data-account-tab="account-4"]')).to_have_attribute("aria-selected", "true")
        page.keyboard.press("Alt+1")
        expect(page.locator('[data-account-tab="account-1"]')).to_have_attribute("aria-selected", "true")
        page.wait_for_function("state.audio?.state === 'running'")
        cabinets[3]["unread_count"] = 3
        expect(page.locator('[data-account-tab="account-4"] .cabinet-tab-count')).to_have_text("3", timeout=8000)
        assert page.evaluate("window.realSoundStates.includes('running')")
        assert not errors
        browser.close()
