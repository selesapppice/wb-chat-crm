"""Seller catalog and current prices stay scoped to the selected product."""
import os
import re
from pathlib import Path

import pytest


def test_seller_product_drawer_fields_and_isolation():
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
    images = []
    photo = "https://basket-01.wbbasket.ru/vol0/part0/784149102/images/big/1.webp"

    def local_only(route):
        if route.request.url == origin:
            return route.fulfill(content_type="text/html", body=html)
        if route.request.url == photo:
            images.append(route.request.url)
            return route.fulfill(content_type="image/svg+xml", body='<svg xmlns="http://www.w3.org/2000/svg"/>')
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
                window.sellerSample = {
                    nm_id: '784149102',
                    catalog: {
                        observed_at: '2026-12-06T22:15:00Z', imtID: 856, vendorCode: 'ABC-9',
                        title: 'Лампа <b>тест</b>', colors: ['белый', 'серый'], stocks: 0,
                        sizes: [{sizeID: 3, skus: ['00012', '00013'], currentPrice: 975, currency: 'RUB'},
                                {sizeID: 4, currentPrice: 0}],
                        meta: {hasDimensionDeviation: false, needKiz: true},
                        certificate: {status: 'XX6'}, feedbacks: {count: 5, rating: 4.8}
                    },
                    prices: {
                        observed_at: '2026-12-06T23:15:00Z', prices: [0, 999], discountedPrices: [750],
                        clubDiscountedPrices: [0], isoCode4217: 'RUB', quarantine: {applied: false}
                    }
                };
                renderProductInfo({card: {nm_id: 784149102}, seller_product: window.sellerSample,
                    chat_context: {order_price: 512, currency: 'RUB'}});
            }""")
            section = page.locator('[data-order-panel="order"] #drawerSellerProduct')
            expect(section).to_be_visible()
            expect(section.locator("details")).to_have_count(4)
            expect(section.locator("details[open]")).to_have_count(0)
            for summary in section.locator("summary").all():
                summary.click()
            for text in ("Лампа <b>тест</b>", "белый, серый", "ABC-9", "00012, 00013", "XX6",
                         "07.12.2026", "01:15", "02:15", "Текущие цены", "975", "999", "750"):
                expect(section).to_contain_text(text)
            expect(section.locator("b")).to_have_count(0)
            expect(section.locator("div:has(> dt:text-is('Остаток, шт.')) > dd")).to_have_text("0")
            expect(section.locator("div:has(> dt:text-is('Карантин цен')) > dd")).to_have_text("Нет")
            expect(section.locator("[data-seller-block=sizes] dt:text-is('Текущая цена')")).to_have_count(1)
            expect(section.locator("[data-seller-block=prices]")).not_to_contain_text("С WB Клубом")
            expect(page.locator("#drawerOrderPrice")).to_contain_text("512")
            for width in (390, 1366):
                page.set_viewport_size({"width": width, "height": 850})
                assert section.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
            page.evaluate("""photo => {
                sellerSample.catalog.meta.ratingData = {rating: 5.3, errors: [
                    {field: 'title', details: ['MessageBrandDuplicated', '<script>code</script>']}]};
                sellerSample.catalog.documents = {overallVerdict: {isFullyChecked:false, status:8},
                    items:[{type:3, verdict:{verified:false, status:9}}]};
                sellerSample.catalog.productImages = [photo, photo.replace('784149102','123')];
                sellerSample.prices.quarantine.softLimit = 2666.67;
                sellerSample.prices.promotions = [{name:'Акция <b>тест</b>', type:'auto-promo',
                    planPrice:3168, entryPrice:3169, endDate:'2026-12-15T20:59:59Z'}];
                renderProductInfo({card:{nm_id:784149102},seller_product:sellerSample});
            }""", photo)
            expect(section.locator("details")).to_have_count(9)
            assert not images
            for summary in section.locator("summary").all():
                summary.click()
            expect(section).to_contain_text("Бренд повторяется в названии")
            expect(section).to_contain_text("<script>code</script>")
            expect(section.locator("script")).to_have_count(0)
            expect(section.locator("b")).to_have_count(0)
            expect(section).to_contain_text("Акция <b>тест</b>")
            expect(section).to_contain_text("само по себе не подтверждает участие")
            assert not images
            section.get_by_role("button", name="Загрузить фото товара").click()
            expect(section.locator(".seller-product-gallery img")).to_have_count(1)
            assert section.locator("img").get_attribute("referrerpolicy") == "no-referrer"
            page.wait_for_function("document.querySelector('.seller-product-gallery img').complete")
            assert images == [photo]
            page.evaluate("""() => renderProductInfo({card:{nm_id:784149102},seller_product:{
                nm_id:'784149102',detail:{nmID:784149102,title:'Карточка',
                  description:'Описание <b>текст</b>',dimensions:{length:11,width:20,height:4,weightBrutto:0.5},
                  characteristics:[{name:'Материал',value:'пластик'}],
                  sizes:[{chrtID:51,skus:['000123'],price:25,currency:'RUB'}],
                  legals:[{type:2,number:'Документ-1',verdict:{status:'UNKNOWN_WB_CODE'}}]}}})""")
            expect(section.locator("details")).to_have_count(4)
            for summary in section.locator("summary").all():
                summary.click()
            expect(section).to_contain_text("Описание <b>текст</b>")
            expect(section.locator("b")).to_have_count(0)
            expect(section).to_contain_text("пластик")
            expect(section).to_contain_text("0,5")
            expect(section).to_contain_text("UNKNOWN_WB_CODE")
            expect(page.locator("#drawerOrderPrice")).to_have_text("—")
            for width in (390,1366):
                page.set_viewport_size({"width":width,"height":850})
                assert section.evaluate("e => e.scrollWidth <= e.clientWidth+1")
            page.evaluate("""() => renderProductInfo({card:{nm_id:784149102},seller_product:{
                nm_id:'784149102',detail:{nmID:784149102,title:'Карточка',imtID:456,
                    observed_at:'2026-12-07T08:00:00Z',isRegionalSizes:false,hasPhotoTags:false,
                    brandInfo:{id:25,originalMark:{isActive:false,expiredAt:'0001-01-01T00:00:00Z'}},
                    autoplay:{enableJamAutoplayingVideo:false},
                    documents:{overallVerdict:{isFullyChecked:false,status:0},
                      items:[{type:2,number:'DOC-1',startDate:'0001-01-01T00:00:00Z',
                              verdict:{verified:false,status:9,reason:'Проверка <b>WB</b>'}}]}}}})""")
            expect(section.locator("details")).to_have_count(3)
            for summary in section.locator("summary").all():
                summary.click()
            expect(section).to_contain_text("DOC-1")
            expect(section).to_contain_text("Проверка <b>WB</b>")
            expect(section.locator("b")).to_have_count(0)
            expect(section.locator("div:has(> dt:text-is('Региональная размерная сетка')) > dd")).to_have_text("Нет")
            expect(section.locator("dt:text-is('Срок отметки бренда WB')")).to_have_count(0)
            expect(section.locator("dt:text-is('Действует с')")).to_have_count(0)
            expect(section.locator("div:has(> dt:text-is('Код результата WB')) > dd")).to_have_text(["0","9"])
            expect(page.locator("#drawerOrderPrice")).to_have_text("—")
            for width in (390,1366):
                page.set_viewport_size({"width":width,"height":850})
                assert section.evaluate("e => e.scrollWidth <= e.clientWidth+1")
            assert images == [photo]
            from tests.test_seller_product_metrics import BODIES, EMPTY
            from app.seller_product_metrics import normalise_metric
            metrics = {"nmID":784149102, "observed_at":"2026-12-07T08:00:00Z",
                       **{kind:normalise_metric(kind,body) for kind,body in BODIES.items()}}
            page.evaluate("""metrics => renderProductInfo({card:{nm_id:784149102},
                seller_product:{nm_id:'784149102',metrics}})""",metrics)
            expect(section.locator("details")).to_have_count(3)
            for summary in section.locator("summary").all():
                summary.click()
            expect(section).to_contain_text("01.12.2026 — 07.12.2026")
            expect(section).to_contain_text("06.12.2026 — 07.12.2026")
            expect(section).to_contain_text("14.12.2025 — 06.12.2026")
            expect(section).to_contain_text("250")
            expect(page.locator("#drawerOrderPrice")).to_have_text("—")
            metrics["priceHistory"] = normalise_metric("priceHistory",EMPTY)
            page.evaluate("""metrics => renderProductInfo({card:{nm_id:784149102},
                seller_product:{nm_id:'784149102',metrics}})""",metrics)
            section.locator('[data-seller-block="price-history-empty"] summary').click()
            expect(section).to_contain_text("WB вернул пустую историю цен")
            expect(section.locator('[data-seller-block="price-history"]')).to_have_count(0)
            page.evaluate("""metrics => renderProductInfo({card:{nm_id:123},
                seller_product:{nm_id:'123',metrics}})""",metrics)
            expect(section).to_be_hidden()
            page.evaluate("""() => renderProductInfo({card: {nm_id: 777},
                seller_product: {nm_id:'777', catalog:null, prices:{prices:[468]}}})""")
            expect(section.locator("details")).to_have_count(1)
            expect(section.locator("details[open]")).to_have_count(0)
            section.locator("summary").click()
            expect(section).to_contain_text("468")
            expect(section).not_to_contain_text("₽")
            expect(section).not_to_contain_text("ABC-9")
            expect(page.locator("#drawerOrderPrice")).to_have_text("—")
            page.evaluate("""() => renderProductInfo({card:{nm_id:777},seller_product:{
                nm_id:'777',public:{nmID:777,title:'Камера <b>тест</b>',description:'Публичное описание',
                observed_at:'2026-12-07T08:00:00Z',characteristics:[{name:'Материал',value:'пластик'}]}}})""")
            expect(section.locator("details")).to_have_count(2)
            for summary in section.locator("summary").all():
                summary.click()
            expect(section).to_contain_text("Публичная карточка WB")
            expect(section).to_contain_text("Публичное описание")
            expect(section).to_contain_text("пластик")
            expect(section.locator("b")).to_have_count(0)
            expect(page.locator("#drawerOrderPrice")).to_have_text("—")
            page.evaluate("""() => renderProductInfo({card:{nm_id:777},seller_product:{
                nm_id:'777',public:{nmID:888,title:'Другой товар'}}})""")
            expect(section).to_be_hidden()
            assert images == [photo]
            for render in [
                "renderProductInfo({card: {nm_id: '777'}, seller_product: window.sellerSample})",
                "renderProductInfo({chat_context: {nm_id: '777'}, seller_product: window.sellerSample})",
                "renderProductInfo({seller_product: {nm_id: '777', prices: null, catalog: null}})",
                "renderProductInfo({seller_product: null})",
                "renderProductInfo({})",
                "resetProductDrawer({})",
            ]:
                page.evaluate("() => { renderProductInfo({seller_product: window.sellerSample}); " + render + "; }")
                expect(section).to_be_hidden()
                expect(section.locator("#drawerSellerProductContent")).to_be_empty()
            assert not errors
        finally:
            context.close()
            browser.close()
