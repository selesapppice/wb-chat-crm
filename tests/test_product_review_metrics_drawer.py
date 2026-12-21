"""Product-wide Seller metrics must not leak into the review for a single order."""
import os
import re
from pathlib import Path

import pytest


def test_product_feedback_drawer_counts_and_isolation():
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright

    app = Path(__file__).resolve().parents[1] / "app"
    template = (app / "templates/index.html").read_text(encoding="utf-8")
    start = template.index('<div class="drawer-backdrop hidden" id="orderDrawer">')
    end = template.index('<div class="backdrop hidden" id="askProductModal">', start)
    html = ('<!doctype html><html data-crm-user-scope="user-1"><head>'
            '<meta charset="utf-8"></head><body>' + template[start:end] + '</body></html>')
    origin = "http://127.0.0.1:8123/"
    errors = []

    def local_only(route):
        if route.request.url == origin:
            return route.fulfill(content_type="text/html", body=html)
        errors.append(route.request.url)
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        context = browser.new_context(service_workers="block", timezone_id="America/Los_Angeles")
        try:
            context.route("**/*", local_only)
            page = context.new_page()
            page.set_default_timeout(4000)
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(origin)
            page.add_style_tag(content=(app / "static/app.css").read_text(encoding="utf-8"))
            for filename in ("cabinet-picker.js", "app.js"):
                script = (app / "static" / filename).read_text(encoding="utf-8")
                if filename == "app.js":
                    script = re.sub(r"\nstart\(\);\s*$", "\n", script)
                page.add_script_tag(content=script)
            page.evaluate("""() => {
                document.querySelector('#orderDrawer').classList.remove('hidden');
                showOrderTab('order');
                window.productSample = {nm_id: '784149102', period_from: '2025-12-08', period_to: '2026-12-06',
                    observed_at: '2026-12-06T22:15:00Z', feedback_count: 429, feedback_rating: 0,
                    stars: [9, 2, 2, 32, 384], disqualified: 63, blocked: 33, frozen: 0, is_shadowed: false};
                renderProductInfo({card: {nm_id: 784149102}, product_feedback: window.productSample});
            }""")
            section = page.locator('[data-order-panel="order"] #drawerProductFeedback')
            expect(section).to_be_visible()
            for text in ("Отзывы о товаре", "для всех покупателей", "во вкладке «Отзыв»",
                         "WB Seller", "08.12.2025", "06.12.2026", "07.12.2026", "01:15"):
                expect(section).to_contain_text(text)
            expect(section.locator(".feedback-totals strong")).to_have_text(["429"])
            expect(section.locator(".feedback-totals")).not_to_contain_text("Рейтинг WB")
            expect(section.locator(".feedback-bar b")).to_have_text(["384", "32", "2", "2", "9"])
            assert section.locator(".feedback-bar").evaluate_all(
                "els => els.map(el => el.dataset.score)") == ["5", "4", "3", "2", "1"]
            percentages = section.locator(".feedback-track i").evaluate_all(
                "els => els.map(el => parseFloat(el.style.width))")
            assert percentages == pytest.approx([n * 100 / 429 for n in [384, 32, 2, 2, 9]], abs=0.001)
            section.locator("summary").click()
            expect(section.locator("details dd")).to_have_text(["63", "33", "0", "Нет"])
            for width in (390, 1366):
                page.set_viewport_size({"width": width, "height": 850})
                assert section.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
            page.evaluate("""() => renderProductInfo({card: {nm_id: '777'},
                product_feedback: {nm_id: '777', feedback_count: 3, feedback_rating: 4.67}})""")
            expect(section.locator(".feedback-totals strong")).to_have_text(["3", "4,67 ★"])
            expect(section.locator("details, .feedback-bars")).to_have_count(0)
            expect(section).not_to_contain_text("784149102")
            for render in [
                "renderProductInfo({card: {nm_id: '777'}, product_feedback: window.productSample})",
                "renderProductInfo({chat_context: {nm_id: '777'}, product_feedback: window.productSample})",
                "renderProductInfo({product_feedback: null})",
                "renderProductInfo({})",
                "resetProductDrawer({})",
            ]:
                page.evaluate("() => { renderProductInfo({product_feedback: window.productSample}); " + render + "; }")
                expect(section).to_be_hidden()
                expect(section.locator("#drawerProductFeedbackContent")).to_be_empty()
            assert not errors
        finally:
            context.close()
            browser.close()
