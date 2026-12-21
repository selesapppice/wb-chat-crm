"""Exercise review navigation with synthetic GET responses and no network traffic."""

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright
from workspace_browser_fixture import workspace_page


ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://review-fixture.test"
PRODUCTS = [
    {"account_id": "zhelezoglo", "nm_id": "589", "supplier_article": "L-A", "product_name": "Лампа",
     "photo_url": "https://product.invalid/lamp.png", "review_count": 1},
    {"account_id": "zhelezoglo", "nm_id": "804", "supplier_article": "L-B", "product_name": "Лампа",
     "photo_url": None, "review_count": 2},
]


def review(product, key):
    return {
        **product, "feedback_id": key, "text": "Полный комментарий " + key, "pros": "Свет", "cons": "Крепёж",
        "rating": 2, "status": "Виден", "status_source": "internal", "was_viewed": False,
        "created_at": "2026-12-04T22:15:00", "product_photo_url": product["photo_url"],
        "seller_answer": "Ответ продавца покупателю", "current_rating_is_negative": True,
        "media": {"photos": [{"fullSizeUrl": "https://buyer.invalid/photo"}], "video": "https://buyer.invalid/video"},
        "rid": "rid-" + key, "chat_id": 45, "returns": [{"request_number": "RT-1", "status": "На проверке"}],
        "order": {"order_id": "WB-9", "status": "Выкуплен"}, "return_history": [],
        "first_version": {"kind": "wb_original", "text": "До изменения", "pros": "", "cons": "", "rating": 1},
    }


REVIEWS = [review(PRODUCTS[0], "one"), review(PRODUCTS[1], "two"), review(PRODUCTS[1], "three")]
STATUS = [{"value": "visible", "label": "Виден"}]


def payload(rows):
    return {"items": rows, "total": len(rows), "shown": len(rows), "page": 1, "pages": 1,
            "has_more": False, "status_options": STATUS}


def run():
    errors, unexpected, queries = [], [], []

    def serve(route):
        parsed = urlsplit(route.request.url)
        if route.request.method != "GET":
            unexpected.append(route.request.method)
            return route.abort()
        if parsed.hostname == "product.invalid":
            return route.fulfill(status=204)
        if parsed.hostname != "review-fixture.test":
            unexpected.append(parsed.hostname)
            return route.abort()
        if parsed.path == "/workspace":
            html = workspace_page(ROOT)
            return route.fulfill(content_type="text/html; charset=utf-8", body=html)
        if parsed.path.startswith("/static/"):
            file = ROOT / "app/static" / Path(parsed.path).name
            return route.fulfill(path=file)
        query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        queries.append((parsed.path, query))
        if parsed.path == "/api/workspace/meta":
            data = {"accounts": [{"id": a, "name": a} for a in ("zhelezoglo", "darashina")],
                    "sources": [], "mode": "demo", "reply_actions": {}}
        elif parsed.path == "/api/workspace/review-products":
            data = payload(PRODUCTS if query["account_id"] == "zhelezoglo" else [])
        elif parsed.path == "/api/workspace/reviews":
            rows = [r for r in REVIEWS if r["account_id"] == query["account_id"]]
            for key in ("nm_id", "feedback_id"):
                if key in query:
                    rows = [r for r in rows if r[key] == query[key]]
            data = payload(rows)
        else:
            unexpected.append(parsed.path)
            return route.abort()
        return route.fulfill(content_type="application/json", body=json.dumps(data))

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 850}, timezone_id="America/New_York")
        page.route("**/*", serve)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(ORIGIN + "/workspace?section=reviews&account_id=zhelezoglo")
        expect(page.locator("[data-review-id]")).to_have_count(3)
        expect(page.locator("[data-review-id=one] time")).to_contain_text("01:15 МСК")
        expect(page.locator("[data-review-id=one]")).to_contain_text("Не просмотрен в WB")
        expect(page.locator("[href*='buyer.invalid']")).to_have_count(0)
        page.locator("#workspaceSearch").fill("Лампа")
        page.wait_for_function("document.activeElement.id === 'workspaceSearch' && state.search === 'Лампа'")
        page.locator("#reviewStatusFilter").select_option("visible")
        page.locator("[data-review-mode=products]").click()
        expect(page.locator("[data-review-product]")).to_have_count(2)
        page.locator("[data-review-product='804']").click()
        expect(page.locator("[data-review-id]")).to_have_count(2)
        expect(page.locator("[data-review-id=one]")).to_have_count(0)
        assert any(p.endswith("/reviews") and q.get("nm_id") == "804" and q.get("status") == "visible"
                   and q.get("q") == "Лампа" for p, q in queries)
        card = page.locator("[data-review-id=three]")
        card.locator("[data-draft-editor] summary").click()
        card.locator("textarea").fill("Неотправленный черновик")
        page.evaluate("render(null, true)")
        expect(card.locator("textarea")).to_be_focused()
        expect(card.locator("textarea")).to_have_value("Неотправленный черновик")
        expect(card.locator("[data-negative-review]")).to_have_count(1)
        card.locator("[data-open-review]").click()
        expect(page.locator(".review-detail")).to_contain_text("Полный комментарий three")
        expect(page.locator(".review-detail")).to_contain_text("Крепёж")
        expect(page.locator(".review-detail")).to_contain_text("RT-1")
        expect(page.locator(".review-detail")).to_contain_text("WB-9")
        expect(page.locator(".review-original")).to_contain_text("До изменения")
        expect(page.locator(".review-detail a[href*='chat_id=45']")).to_have_count(1)
        expect(page.locator("[href*='buyer.invalid']")).to_have_count(2)
        expect(page.locator(".review-detail textarea")).to_have_value("Неотправленный черновик")
        page.locator("[data-review-list]").click()
        expect(page.locator("[data-open-review=three]")).to_be_focused()
        expect(page.locator("[data-review-product='804']")).to_have_attribute("aria-pressed", "true")
        expect(page.locator("[data-review-id=three] textarea")).to_have_value("Неотправленный черновик")
        expect(page.locator("[href*='buyer.invalid']")).to_have_count(0)
        page.goto(ORIGIN + "/workspace?section=reviews&account_id=zhelezoglo&feedback_id=one")
        expect(page.locator(".review-detail")).to_contain_text("Полный комментарий one")
        page.locator("[data-review-list]").click()
        expect(page.locator("[data-review-product='804']")).to_have_attribute("aria-pressed", "true")
        page.locator("[data-account-tab=darashina]").click()
        expect(page.locator(".empty")).to_be_visible()
        page.locator("[data-account-tab=zhelezoglo]").click()
        expect(page.locator("[data-review-product='804']")).to_have_attribute("aria-pressed", "true")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        browser.close()
    assert not errors, errors
    assert not unexpected, unexpected
    print("review_workspace_ui=ok")


if __name__ == "__main__":
    run()
