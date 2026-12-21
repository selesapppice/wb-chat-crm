"""Measure real layout with Windows-style scrollbars. All requests are intercepted."""
import os
from pathlib import Path
from urllib.parse import urlsplit
import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape
from workspace_browser_fixture import signed_in_request

ROOT = Path(__file__).resolve().parents[1]
ACCOUNTS = [{"id":f"test-{n}", "name": f"Учебный кабинет {n+1}", "unread_count": 0 if n%2==0 else 37349,
             "configured":False, "message_mode":"read_only"} for n in range(12)]


@pytest.fixture
def ui():
    pw = pytest.importorskip("playwright.sync_api")
    env = Environment(loader=FileSystemLoader(ROOT / "app/templates"), autoescape=select_autoescape(("html",)))
    def shell(template):
        return env.get_template(template).render(local_state_scope="user-1", request=signed_in_request("user-1"),
                            app_version="0.5.0", operation_types={}, allowed=["chats","orders","reports","reviews","analytics","returns","questions"], url_for=lambda _, path: "/static/" + path)
    pages = {"/":shell("index.html"), "/workspace":shell("workspace.html")}
    errors = []
    def serve(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "layout.test" or req.method != "GET":
            errors.append((req.method, url.hostname))
            return route.abort()
        if url.path in pages:
            return route.fulfill(content_type="text/html; charset=utf-8", body=pages[url.path])
        if url.path.startswith("/static/"):
            return route.fulfill(path=ROOT / "app/static" / Path(url.path).name)
        if url.path in ("/api/accounts", "/api/workspace/meta"):
            return route.fulfill(json={"accounts": ACCOUNTS, "mode":"live", "sources": []})
        if url.path == "/api/chats":
            return route.fulfill(json={"chats": [], "total": 0})
        return route.fulfill(json={"items":[], "page":1, "pages":1, "total":0, "official_items": [],
              "message":"Вопросы ещё не получены для выбранного кабинета."})
    with pw.sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"),
                         ignore_default_args=["--hide-scrollbars"])
        try:
            page = browser.new_page(service_workers="block")
            page.set_default_timeout(4000)
            page.route("**/*", serve)
            page.on("pageerror", lambda exc: errors.append(str(exc)[:120]))
            yield page
            assert not errors
        finally:
            browser.close()
