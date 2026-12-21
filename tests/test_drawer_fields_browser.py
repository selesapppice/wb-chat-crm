"""Exercise the real order drawer with synthetic products and return history only."""

import os
import re
from pathlib import Path

import pytest


def test_drawer_clears_previous_product_and_keeps_return_dates_separate(tmp_path):
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright

    app = Path(__file__).resolve().parents[1] / "app"
    template = (app / "templates/index.html").read_text(encoding="utf-8")
    start = template.index('<div class="drawer-backdrop hidden" id="orderDrawer">')
    end = template.index('<div class="backdrop hidden" id="askProductModal">', start)
    html = ('<!doctype html><html data-crm-user-scope="user-1"><head>'
            '<meta charset="utf-8"><style>.hidden {display:none!important}</style></head>'
            '<body>' + template[start:end] + '</body></html>')
    origin = "http://127.0.0.1:8123/"
    photo = "https://basket-01.wbbasket.ru/vol0/part0/521/images/big/1.webp"
    photo_requests = []
    errors = []

    def local_only(route):
        if route.request.url == origin:
            return route.fulfill(content_type="text/html", body=html)
        if route.request.url == photo:
            photo_requests.append(route.request.headers.get("referer"))
            return route.fulfill(content_type="image/svg+xml",
                                 body='<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"/>')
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
            styles = re.findall(r"(?:path='|href=\"/static/)([^?'\"/]+\.css)", template)
            assert "app.css" in styles
            for filename in styles:
                page.add_style_tag(content=(app / "static" / filename).read_text(encoding="utf-8"))
            for filename in ("cabinet-picker.js", "customer-media.js", "app.js"):
                script = (app / "static" / filename).read_text(encoding="utf-8")
                if filename == "app.js":
                    # Keep the actual renderers without starting polling or a chat session.
                    script = re.sub(r"\nstart\(\);\s*$", "\n", script)
                page.add_script_tag(content=script)
            page.evaluate("""photo => {
                window.WbReturnDeadlines = {configure() {}, mount() {}};
                window.WbReturnDecision = {mount() {}, unmount() {}};
                document.querySelector('#orderDrawer').classList.remove('hidden');
                showOrderTab('order');
                renderProductInfo({
                    card: {title: 'Лампа', nm_id: '521', photo_url: photo},
                    price: {price: 980, discounted_price: 882, club_price: 870, discount: 10,
                            currency: 'RUB', sizes: [{name: 'S', price: 980}, {name: 'M', price: 995}]}
                });
            }""", photo)
            image = page.locator("#drawerProductImage")
            expect(image).to_be_hidden()
            assert not image.get_attribute("src") and not photo_requests
            page.get_by_role("button", name="Показать фото", exact=True).click()
            expect(image).to_have_attribute("src", photo)
            expect(image).to_be_visible()
            assert photo_requests == [None]
            prices = {"drawerBasePrice": "980", "drawerDiscountedPrice": "882", "drawerClubPrice": "870"}
            for field, amount in prices.items():
                expect(page.locator("#" + field)).to_contain_text(amount)
            expect(page.locator("#drawerDiscount")).to_contain_text("10%")
            expect(page.locator("#drawerSizePrices")).to_contain_text("995")

            page.evaluate("() => renderProductInfo({card: {title: 'Чайник', nm_id: '777'}})")
            expect(page.locator("#drawerProduct")).to_have_text("Чайник")
            expect(image).to_be_hidden()
            assert not image.get_attribute("src")
            expect(page.locator("#drawerProductPlaceholder")).to_be_visible()
            expect(page.get_by_role("button", name="Показать фото", exact=True)).to_have_count(0)
            for field in (*prices, "drawerDiscount", "drawerSizePrices"):
                assert not re.search(r"\d", page.locator("#" + field).text_content())

            page.evaluate("""() => {
                const card = {case_context: {
                    return_claim_created_at: null, return_created_at: '2026-12-02',
                    return_operations: [
                        {id: 'R-1', date: '2026-12-01', amount: 125, currency: 'RUB'},
                        {id: 'R-2', date: '2026-12-02', amount: 250, currency: 'RUB'}
                    ]
                }, return: {source: 'report'}, review: {lookup: 'no_saved_match'}};
                state.activeChat = {id: 1, account_id: 'zhelezoglo', wb_chat_id: 'demo',
                                    article: '777', messages: [], case_card: card};
                showOrderTab('return');
                renderCaseTabs(state.activeChat, card);
            }""")
            expect(page.locator('[data-order-panel="return"]')).to_be_visible()
            operations = page.locator("#drawerReturnOperations")
            expect(operations).to_be_visible()
            for value in ("R-1", "R-2", "125", "250", "01.12.2026", "02.12.2026", "₽"):
                expect(operations).to_contain_text(value)
            # The legacy date belongs to the last operation, not to a claim.
            created = page.locator("#drawerReturnCreated")
            expect(created).to_have_count(1)
            assert not re.search(r"\d", created.text_content())
            for width in (1440, 1024, 768, 390):
                page.set_viewport_size({"width": width, "height": 900})
                for panel in ("order", "return", "review"):
                    page.evaluate("panel => showOrderTab(panel)", panel)
                    page.screenshot(path=str(tmp_path / f"drawer-{panel}-{width}.png"), full_page=True)
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (panel, width)
            assert not errors
        finally:
            context.close()
            browser.close()
