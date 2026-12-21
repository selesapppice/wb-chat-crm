"""Use the normal workspace in two browser tabs with an offline WB decision fixture."""
import json
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from workspace_browser_fixture import workspace_page


ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://returns-fixture.test"
NUMBER = "3a200000-0000-4000-8000-000000000001"


def run():
    writes, errors = [], []
    template = {"id": 5, "title": "Уточнение", "text": "Пришлите фотографию товара.", "can_manage": False}
    options = [
        {"code": "approve1", "label": "Одобрить с возвратом", "decision": "approve"},
        {"code": "autorefund1", "label": "Одобрить без возврата товара", "decision": "approve"},
        {"code": "rejectcustom", "label": "Своя причина", "decision": "reject", "comment_required": True, "comment_allowed": True},
    ]

    def serve(route):
        url = urlsplit(route.request.url)
        path, method = url.path, route.request.method
        if url.hostname != "returns-fixture.test":
            raise AssertionError("Unexpected external request")
        if path == "/workspace":
            return route.fulfill(content_type="text/html; charset=utf-8", body=workspace_page(ROOT))
        if path.startswith("/static/"):
            return route.fulfill(path=ROOT / "app/static" / Path(path).name)
        if path == "/api/workspace/meta":
            data = {"accounts": [{"id": "a", "name": "Кабинет А"}], "mode": "demo", "sources": [], "reply_actions": {}}
        elif path == "/api/workspace/returns" and method == "GET":
            data = {"items": [{"request_number": NUMBER, "account_id": "a", "product_name": "Лампа"}], "total": 1, "history": []}
        elif path == "/api/reply-templates/a" and url.query == "kind=return":
            data = {"templates": [template], "authenticated": True, "can_manage_shared": False}
        elif path == f"/api/workspace/returns/a/{NUMBER}/decision":
            if method == "POST":
                writes.append(route.request.post_data_json)
                data = {"ok": True, "action": "rejectcustom", "status": "verified"}
            else:
                data = {"enabled": not writes, "actions": options, "request_number": NUMBER,
                        "result": {"status": "verified", "action": "rejectcustom"} if writes else None}
        else:
            raise AssertionError("Unexpected local fixture request: " + path)
        return route.fulfill(content_type="application/json", body=json.dumps(data))

    with sync_playwright() as pw:
        with pw.chromium.launch() as browser:
            context = browser.new_context()
            context.route("**/*", serve)
            first, second = context.new_page(), context.new_page()
            for page in (first, second):
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.goto(ORIGIN + "/workspace?section=returns&account_id=a&request_number=" + NUMBER)
                expect(page.locator(".rd-approve")).to_have_count(2)
            first.get_by_role("button", name="Одобрить с возвратом", exact=True).click()
            first.get_by_role("button", name="Отмена", exact=True).click()
            first.locator(".rd-reject select").select_option("rejectcustom")
            first.locator("[data-confirm-decision]").click()
            assert writes == []
            first.locator("[data-return-templates]").click()
            expect(first.locator("#questionTemplateHeading")).to_have_text("Шаблоны для возвратов")
            first.locator(".qt-insert").click()
            expect(first.locator("[data-return-comment]")).to_have_value(template["text"])
            first.locator("[data-confirm-decision]").click()
            for page in (first, second):
                expect(page.locator(".rd-status")).to_have_text("WB подтвердил решение.")
                expect(page.locator("[data-confirm-decision]")).to_have_count(0)
    assert writes == [{"decision": "reject", "action_code": "rejectcustom", "confirmation": NUMBER, "comment": template["text"]}]
    assert not errors, errors
    print("return_decision_two_tabs=ok")


if __name__ == "__main__":
    run()
