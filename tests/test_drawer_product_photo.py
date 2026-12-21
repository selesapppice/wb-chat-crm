"""Order photos must not initiate a Seller request on drawer open or account change."""

import os
from pathlib import Path

import pytest


def test_drawer_product_photo_is_opt_in_and_scoped():
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright

    source = (Path(__file__).resolve().parents[1] / "app/static/app.js").read_text(encoding="utf-8")
    renderers = source[source.index("function safeImageUrl"):source.index("function statusLabel(")]
    origin = "http://127.0.0.1:8123/"
    photo = "https://basket-01.wbbasket.ru/vol0/part0/521/images/big/1.webp"
    local = origin + "static/product.webp"
    requests = []

    def fixture(route):
        if route.request.url == origin:
            return route.fulfill(content_type="text/html", body=(
                '<meta charset="utf-8"><style>.hidden{display:none}</style>'
                '<img id="drawerProductImage"><span id="drawerProductPlaceholder"></span>'
            ))
        requests.append(route.request.url)
        return route.fulfill(content_type="image/svg+xml",
                             body='<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"/>')

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        try:
            page = browser.new_page(service_workers="block")
            page.set_default_timeout(3500)
            page.route("**/*", fixture)
            page.goto(origin)
            page.add_script_tag(content="""
                const $ = selector => document.querySelector(selector);
                const state = {activeChat: {id: 1, account_id: 'one'}};
                const sameChat = (a,b) => a?.account_id === b?.account_id && a?.id === b?.id;
                const render = photo_url => renderDrawerProductImage({nm_id: '521', title: 'Лампа', photo_url});
            """ + renderers)
            image = page.locator("#drawerProductImage")
            for unsafe in (photo.replace("https:", "http:"), photo.replace("ru/", "ru.evil.invalid/"),
                           photo.replace("basket-", "name:secret@basket-"), photo + "?token=example",
                           photo.replace("521", "522"), "javascript:alert(1)", "/api/media/one/chat/42/abc"):
                page.evaluate("url => render(url)", unsafe)
                assert not image.get_attribute("src")
                expect(page.locator("button")).to_have_count(0)
            page.evaluate("url => render(url)", photo.removeprefix("https:"))
            expect(page.locator("button")).to_have_text("Показать фото")
            page.evaluate("() => {state.activeChat = {id: 1, account_id: 'two'};}")
            page.locator("button").click()
            assert not image.get_attribute("src") and not requests
            page.evaluate("url => render(url)", photo)
            page.locator("button").click()
            expect(image).to_be_visible()
            assert requests == [photo]
            page.evaluate("url => render(url)", photo)
            expect(image).to_be_hidden()
            assert not image.get_attribute("src")
            page.evaluate("() => render('/static/product.webp')")
            expect(image).to_be_visible()
            assert requests == [photo, local]
        finally:
            browser.close()
