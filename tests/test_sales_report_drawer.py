"""The sales report must stay separate from the buyer's purchase price."""

import os
import re
from pathlib import Path

import pytest


def test_sales_report_rows_sources_and_chat_switch():
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright

    app = Path(__file__).resolve().parents[1] / "app"
    template = (app / "templates/index.html").read_text(encoding="utf-8")
    start = template.index('<div class="drawer-backdrop hidden" id="orderDrawer">')
    end = template.index('<div class="backdrop hidden" id="askProductModal">', start)
    html = ('<!doctype html><html data-crm-user-scope="user-1"><head><meta charset="utf-8">'
            '<style>.hidden{display:none!important}</style></head><body>'
            + template[start:end] + '</body></html>')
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
            for filename in ("cabinet-picker.js", "customer-media.js", "app.js"):
                script = (app / "static" / filename).read_text(encoding="utf-8")
                if filename == "app.js":
                    script = re.sub(r"\nstart\(\);\s*$", "\n", script)
                page.add_script_tag(content=script)
            page.evaluate("""() => {
                document.querySelector('#orderDrawer').classList.remove('hidden');
                showOrderTab('order');
                window.sampleSales = {
                    chat_context: {order_date: '2026-11-30', date_sources: {order_date: 'sales_report'},
                                   warehouse: 'Север', warehouse_source: 'sales_report'},
                    sales_report: {observed_at: '2026-12-05T23:10:00Z', rows: [
                        {operation: 'sale', order_date: '2026-11-30', event_date: '2026-12-01',
                         amount: '1234.50', currency: 'RUB', warehouse: 'Север'},
                        {operation: 'return', order_date: '2026-11-30', event_date: '2026-12-03',
                         amount: '250.25', currency: null, warehouse: 'Склад <b>А</b>'},
                        {operation: 'fee', amount: '998', currency: 'RUB'}
                    ]}
                };
                renderProductInfo(window.sampleSales);
            }""")
            report = page.locator("#drawerSalesReport")
            rows = report.locator("dl")
            expect(report).to_be_visible()
            expect(report.locator("h3")).to_have_text("Отчёт о реализации WB")
            expect(rows).to_have_count(2)
            expect(page.locator("#drawerSalesReportObserved")).to_contain_text("06.12.2026")
            expect(page.locator("#drawerOrderDate")).to_contain_text("30.11.2026 · из отчёта WB")
            expect(page.locator("#drawerWarehouse")).to_contain_text("Север · из отчёта WB")
            expect(page.locator("#drawerOrderPrice")).to_have_text("—")
            expect(rows.first.locator("dd").first).to_have_text(re.compile(r"1\s?234,50\s*₽"))
            for value in ("Сумма реализации по отчёту", "Дата заказа", "30.11.2026",
                          "Дата продажи", "01.12.2026", "Север"):
                expect(rows.first).to_contain_text(value)
            for value in ("Сумма возврата по отчёту", "250,25", "валюта не указана", "Дата возврата",
                          "03.12.2026", "Склад <b>А</b>"):
                expect(rows.last).to_contain_text(value)
            expect(rows.last).not_to_contain_text("₽")
            expect(rows.last.locator("b")).to_have_count(0)

            page.evaluate("() => renderProductInfo({chat_context: {warehouse: 'Другой склад', "
                          "order_date: '2026-12-04', order_price: 755, currency: 'RUB'}})")
            expect(report).to_be_hidden()
            expect(rows).to_have_count(0)
            expect(page.locator("#drawerSalesReportObserved")).to_have_text("")
            expect(page.locator("#drawerOrderPrice")).to_contain_text("755")
            expect(page.locator("#drawerWarehouse")).to_have_text("Другой склад")
            expect(page.locator("#drawerOrderDate")).to_have_text("04.12.2026")

            page.evaluate("() => renderProductInfo({sales_report: {rows: [{operation:'sale', amount:null}]}})")
            expect(rows).to_have_count(1)
            expect(rows.first.locator("dd").first).to_have_text("—")
            expect(page.locator("#drawerSalesReportObserved")).to_be_hidden()
            page.evaluate("() => renderProductInfo({sales_report: {rows: []}})")
            expect(report).to_be_hidden()
            expect(rows).to_have_count(0)
            page.evaluate("() => { renderProductInfo(window.sampleSales); resetProductDrawer({}); }")
            expect(report).to_be_hidden()
            expect(rows).to_have_count(0)
            page.evaluate("""() => {
                window.WbReturnDeadlines = {configure() {}, mount() {}};
                window.WbReturnDecision = {mount() {}, unmount() {}};
                window.showReturns = (rows, details = {}, ids = []) => {
                    const card = {sales_report: {rows}, case_context: details,
                                  return: {linked_numbers: ids}, review: {lookup: 'no_saved_match'}};
                    state.activeChat = {id: 1, account_id: 'zhelezoglo', wb_chat_id: 'demo',
                                        article: '777', messages: [], case_card: card};
                    showOrderTab('return');
                    renderCaseTabs(state.activeChat, card);
                };
                window.showReturns(window.sampleSales.sales_report.rows);
            }""")
            returned = page.locator("#drawerSalesReturns")
            expect(returned).to_be_visible()
            expect(returned.locator("dl")).to_have_count(1)
            expect(returned).to_contain_text("Только просмотр")
            expect(returned).to_contain_text("250,25")
            expect(returned).not_to_contain_text("Сумма реализации")
            expect(returned.locator("button, input, a")).to_have_count(0)
            expect(page.locator("#drawerReturnNotice")).to_contain_text("Связанная заявка покупателя пока не найдена")
            expect(page.locator("#drawerClaimLink")).to_be_hidden()
            page.evaluate("""() => {
                window.knownReturn = {...window.sampleSales.sales_report.rows[1], currency: 'RUB'};
                window.historyContext = {return_request_number: 'claim-1', return_status: 'В работе',
                    return_operations: [{id: 'R-1', date: '2026-12-02T22:00:00Z', amount: 250.25, currency: 'RUB'}]};
                window.showReturns([window.knownReturn], window.historyContext, ['claim-1']);
            }""")
            expect(page.locator("#drawerClaimLink")).to_be_visible()
            expect(page.locator("#drawerReturnNumber")).to_have_text("claim-1")
            expect(page.locator("#drawerReturnOperations")).to_contain_text("250,25")
            expect(returned.locator("dl")).to_have_count(0)
            expect(page.locator("#drawerSalesReturnsOverlap")).to_be_visible()
            expect(page.locator("#drawerReturnNotice")).to_be_hidden()
            page.evaluate("() => window.showReturns([window.knownReturn, window.knownReturn], window.historyContext)")
            expect(returned.locator("dl")).to_have_count(2)
            page.evaluate("() => window.showReturns([window.sampleSales.sales_report.rows[0]])")
            expect(returned).to_be_hidden()
            expect(returned.locator("dl")).to_have_count(0)
            expect(page.locator("#drawerReturnHistory")).to_be_hidden()
            assert not errors
        finally:
            context.close()
            browser.close()
