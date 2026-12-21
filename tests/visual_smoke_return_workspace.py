"""Verify return browsing and cross-window updates with synthetic GET responses."""

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright
from workspace_browser_fixture import workspace_page


ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://returns-fixture.test"
HISTORY = [{"account_id": "a", "sale_id": f"SALE-{i}", "nm_id": "12", "amount": 240, "currency": "RUB",
            "event_date": "2026-12-05T07:15:00"} for i in range(27)]


def claim(account, number):
    return {"account_id": account, "request_number": number, "product_name": "Товар " + account, "nm_id": "12",
            "supplier_article": "S-12", "status_label": None, "status": "Статус 0 · деталь 0",
            "reason": "Не подошёл размер", "comment": "Короткий шнур", "raw_price": 123456789,
            "created_at": "2026-12-05T12:15:00Z", "order_at": "2026-12-01T10:00:00",
            "amount": 1000, "currency": "RUB", "amount_source": "linked_order", "auto_approve_at": None,
            "chat_id": 7, "order": {"order_id": "ORDER-12", "rid": "rid", "status": "Выкуплен"},
            "reviews": [{"account_id": account, "feedback_id": "review-id"}],
            "reports": [{"account_id": account, "chat_id": 7, "id": 13, "report_date": "2026-12-05"}],
            "related_history": [HISTORY[1]], "photos": ["https://buyer.invalid/photo"], "videos": ["https://buyer.invalid/video"]}


def run():
    rows = [claim("a", f"RET-{i:02}") for i in range(51)] + [claim("b", "RET-50")]
    rows[0]["auto_approve_at"] = "2035-01-03T10:00:00+03:00"
    rows[1]["auto_approve_at"] = "2020-01-03T10:00:00Z"
    rows[2]["auto_approve_at"] = "2026-12-18T10:00:00"
    unexpected, errors, media_requests = [], [], []

    def serve(route):
        parsed = urlsplit(route.request.url)
        if route.request.method != "GET":
            unexpected.append(route.request.method)
            return route.abort()
        if parsed.hostname == "buyer.invalid":
            media_requests.append(parsed.path)
            return route.fulfill(status=204)
        if parsed.hostname != "returns-fixture.test":
            unexpected.append(parsed.hostname)
            return route.abort()
        path = parsed.path
        if path == "/workspace":
            html = workspace_page(ROOT)
            return route.fulfill(content_type="text/html; charset=utf-8", body=html)
        if path.startswith("/static/"):
            return route.fulfill(path=ROOT / "app/static" / Path(path).name)
        q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        if path == "/api/workspace/meta":
            data = {"accounts": [{"id": a, "name": a} for a in ("a", "b")], "mode": "demo", "sources": [], "reply_actions": {}}
        elif path == "/api/workspace/returns":
            matches = [r for r in rows if r["account_id"] == q["account_id"] and
                       (r["request_number"] == q["request_number"] if "request_number" in q else q.get("q", "") in r["request_number"])]
            page_number, size = int(q.get("page", 1)), int(q.get("page_size", 50))
            hp, hs = int(q.get("history_page", 1)), int(q.get("history_page_size", 25))
            history = HISTORY if q["account_id"] == "a" else []
            data = {"items": matches[(page_number-1)*size:page_number*size], "total": len(matches), "page": page_number,
                    "pages": max(1, (len(matches)+size-1)//size), "history": history[(hp-1)*hs:hp*hs],
                    "history_total": len(history), "history_page": hp, "history_pages": max(1, (len(history)+hs-1)//hs)}
        elif path.endswith("/decision"):
            data = {"actions": [{"decision": "reject", "code": "rejectcustom", "label": "Другая причина",
                                 "comment_required": True, "comment_allowed": True}], "enabled": True, "result": None}
        else:
            unexpected.append(path)
            return route.abort()
        return route.fulfill(content_type="application/json", body=json.dumps(data))

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 850})
        page.route("**/*", serve)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(ORIGIN + "/workspace?section=returns&account_id=a")
        expect(page.locator("[data-return-id]")).to_have_count(50)
        expect(page.locator("[data-return-deadline]")).to_have_count(2)
        expect(page.locator(".return-deadline.elapsed")).to_contain_text("срок WB истёк")
        assert not media_requests
        assert "Статус 0" not in page.locator("#content").inner_text()
        assert "123456789" not in page.locator("#content").inner_text()
        page.locator(".return-ledger summary").click()
        page.locator('[data-return-history-page="2"]').click()
        expect(page.locator(".return-history-line")).to_have_count(2)
        page.locator('[data-return-page="2"]').click()
        expect(page.locator("[data-return-id]")).to_have_count(1)
        page.locator("#workspaceSearch").fill("RET-50")
        expect(page.locator(".return-ledger")).to_have_count(0)
        page.locator("[data-open-return=RET-50]").click()
        expect(page.locator(".return-detail")).to_contain_text("Короткий шнур")
        expect(page.locator(".return-detail")).to_contain_text("Не подошёл размер")
        expect(page.locator(".return-media a")).to_have_count(2)
        expect(page.locator(".return-links a[href*='feedback_id=review-id']")).to_have_count(1)
        expect(page.locator(".return-links a[href*='report_id=13']")).to_have_count(1)
        page.locator("[data-return-order] summary").click()
        expect(page.locator("[data-return-order]")).to_contain_text("ORDER-12")
        page.wait_for_function("location.search.includes('panel=order')")
        page.locator("[data-return-decision] select").select_option("rejectcustom")
        page.locator("[data-return-comment]").fill("Сохранить фокус")
        page.evaluate("render(null, true)")
        expect(page.locator("[data-return-comment]")).to_be_focused()
        expect(page.locator("[data-return-comment]")).to_have_value("Сохранить фокус")
        # A second CRM window announces an update without performing any external action.
        rows[50]["status_label"] = "Обработана"
        page.evaluate("""() => { const bus = new BroadcastChannel('wbcrm-return-decisions');
          bus.postMessage({accountId:'a',requestNumber:'RET-50'}); bus.close(); }""")
        expect(page.locator(".return-detail header")).to_contain_text("Обработана")
        page.locator("[data-return-list]").click()
        expect(page.locator("[data-open-return=RET-50]")).to_be_focused()
        expect(page.locator("#workspaceSearch")).to_have_value("RET-50")
        page.goto(ORIGIN + "/workspace?section=returns&account_id=b&request_number=RET-50&panel=order")
        expect(page.locator(".return-detail header")).to_contain_text("Товар b")
        expect(page.locator("[data-return-order]")).to_have_attribute("open", "")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        browser.close()
    assert not errors, errors
    assert not unexpected, unexpected
    print("return_workspace_ui=ok")


if __name__ == "__main__":
    run()
