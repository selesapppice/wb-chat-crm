"""Verify that each overview metric reports missing dates for its own population."""
from pathlib import Path

import pytest


def test_undated_buyouts_are_independent_of_claims_and_orders():
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright

    script = Path(__file__).resolve().parents[1] / "app/static/analytics-overview.js"
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<main></main>"))
        page.goto("http://overview.test/")
        page.add_script_tag(path=str(script))
        page.evaluate("""() => {
            window.readJson = () => ({group: "claims"});
            window.draw = (buyouts, period = "week", section = null) => {
                window.getJson = async () => ({
                    chats: {}, values: {}, interval: "day", timeline: [],
                    undated: {claims: 5, orders: 11, history_returns: 13, buyouts}
                });
                return WbAnalyticsOverview.display(document.querySelector("main"),
                    {query: "", accountId: "test", period, isCurrent: () => true}, section);
            };
        }""")
        metrics = ("buyouts", "buyouts_returned", "return_rate_pct")
        selector = page.get_by_label("Показатель")
        note = page.locator(".ov-detail .ov-note")
        prefix = "Без даты WB за пределами выборки · "
        page.evaluate("draw(2)")
        for metric, count in {**dict.fromkeys(metrics, 2), "claims": 5, "returned_orders_pct": 11,
                              "history_returns": 13}.items():
            selector.select_option(metric)
            expect(note).to_have_text(prefix + str(count))
        page.evaluate("draw(0)")
        for metric in metrics:
            selector.select_option(metric)
            expect(note).to_have_count(0)
        page.evaluate("draw(2, 'all')")
        selector.select_option("return_rate_pct")
        expect(note).to_have_count(0)
        page.evaluate("draw(2, 'week', 'claims')")
        expect(page.locator('[data-ov-return-metric="return_rate_pct"] .ov-note')).to_have_text(prefix + "2")
        browser.close()
