"""Only local markup and synthetic price observations are used."""

import os
import re
from pathlib import Path

import pytest


def test_product_drawer_partial_dimensions_and_all_size_prices():
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright

    app = Path(__file__).resolve().parents[1] / "app"
    template = (app / "templates/index.html").read_text(encoding="utf-8")
    start = template.index('<div class="drawer-backdrop hidden" id="orderDrawer">')
    end = template.index('<div class="backdrop hidden" id="askProductModal">', start)
    html = ('<!doctype html><html data-crm-user-scope="user-1"><head><meta charset="utf-8"></head>'
            '<body>' + template[start:end] + '</body></html>')
    origin = "http://127.0.0.1:8123/"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844}, service_workers="block")
            page.set_default_timeout(3500)
            page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html)
                       if route.request.url == origin else route.abort())
            page.goto(origin)
            page.add_style_tag(content=(app / "static/app.css").read_text(encoding="utf-8"))
            for file in ("cabinet-picker.js", "customer-media.js", "app.js"):
                script = (app / "static" / file).read_text(encoding="utf-8")
                page.add_script_tag(content=re.sub(r"\nstart\(\);\s*$", "\n", script))
            page.evaluate("""() => {
                document.querySelector('#orderDrawer').classList.remove('hidden');
                showOrderTab('order');
                renderProductInfo({
                    card: {title: 'Лампа', dimensions: {width: 8, height: 15}},
                    price: {price: 940, discounted_price: 800, club_price: 780, discount: 15,
                            club_discount: 0, currency: 'RUB', currency_confirmed: true,
                            sizes: [{name: 'M', price: 940, discounted_price: 800, club_price: 780}]}
                });
            }""")
            expect(page.locator("#drawerDimensions")).to_have_text("Ширина 8 см · Высота 15 см")
            expect(page.locator("#drawerClubDiscount")).to_have_text("0%")
            sizes = page.locator("#drawerSizePrices")
            expect(sizes.locator("h4")).to_have_text("Размер · M")
            for value in ("940", "800", "780", "₽"):
                expect(sizes).to_contain_text(value)
            page.evaluate("""() => renderProductInfo({
                card: {dimensions: {length: 2, width: 4, height: 3}},
                price: {price: 450, currency: null, sizes: [
                    {name: '<img src=x>', price: 450}, {name: 'М', price: 590},
                    {name: 'L', price: 630}, {name: 'XL', price: 980, club_price: 820}
                ]}
            })""")
            expect(page.locator("#drawerDimensions")).to_have_text("2 × 4 × 3 см")
            expect(page.locator("#drawerClubDiscount")).to_have_text("—")
            expect(page.locator("#drawerBasePrice")).to_contain_text("от 450")
            expect(sizes.locator("img")).to_have_count(0)
            sizes.locator("summary").click()
            expect(sizes.locator("section")).to_have_count(4)
            expect(sizes.locator("section").last).to_contain_text("820")
            expect(sizes).to_contain_text("валюта не указана")
            assert sizes.evaluate("(el) => el.scrollWidth <= el.clientWidth + 1")
            page.evaluate("() => renderProductInfo({card: {title: 'Другая позиция'}})")
            expect(sizes).to_be_empty()
            expect(page.locator("#productPriceCard")).to_be_hidden()
            expect(page.locator("#drawerDimensions")).to_have_text("—")
        finally:
            browser.close()
