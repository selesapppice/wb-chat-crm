"""Daily coverage is explicit and cannot look like zero for unavailable data."""
import os
from pathlib import Path
from playwright.sync_api import sync_playwright,expect


def test_daily_panel_unknown_zero_partial_conflicts_and_clear():
    root=Path(__file__).resolve().parents[1]
    script=(root/"app/static/analytics-dimensions.js").read_text(encoding="utf8").replace(
        "return {display, resetPages, claimReasons};",
        "return {display, resetPages, claimReasons, sellerMetricsPanel};")
    sample=dict(product_name="<b>Товар</b>",article="123",account_name="Железогло",
                date_from="2026-12-07",date_to="2026-12-07",orders=0,days_with_data=1,
                expected_days=1,days_without_data=0,partial_days=1,conflicting_days=0,
                observed_at="2026-12-07T08:00:00")
    second=dict(sample,article="456",product_name="Нет истории",orders=None,days_with_data=0,
                days_without_data=1,partial_days=0,conflicting_days=1,observed_at=None)
    payload=dict(rows=[],daily_orders=dict(rows=[sample,second],by_day=[
        dict(date="2026-12-07",orders=0,products_with_data=1,products_total=2,partial_products=1)],
        invalid_records=1))
    requests=[]
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        page=browser.new_page(viewport={"width":1280,"height":920},service_workers="block")
        page.route("**/*",lambda route:(requests.append(route.request.url),route.abort())[-1])
        page.set_content('<meta charset="utf-8"><main id="panel" class="an-view" style="max-width:100%;padding:24px"></main>')
        for name in ("app.css","workspace.css","analytics-workspace.css"):
            page.add_style_tag(content=(root/"app/static"/name).read_text(encoding="utf8"))
        page.add_script_tag(content="""function escapeHtml(text){
            const s=document.createElement('span');s.textContent=String(text);return s.innerHTML;}"""+script)
        page.evaluate("d=>document.querySelector('#panel').innerHTML=WbAnalyticsDimensions.sellerMetricsPanel(d)",payload)
        host=page.locator("[data-seller-daily-orders]")
        host.locator("[data-daily-products] summary").click()
        rows=host.locator("[data-daily-products] tbody tr")
        expect(rows.nth(0).locator("td").nth(3)).to_have_text("0")
        expect(rows.nth(1).locator("td").nth(3)).to_have_text("—")
        expect(rows.nth(0)).to_contain_text("Неполных дней: 1")
        expect(rows.nth(1)).to_contain_text("Нет данных")
        expect(rows.nth(1)).to_contain_text("Противоречий: 1")
        expect(rows.nth(0)).to_contain_text("11:00")
        expect(host.locator("b")).to_have_count(0)
        expect(host).to_contain_text("<b>Товар</b>")
        host.locator("[data-daily-dates] summary").click()
        expect(host.locator("[data-daily-dates]")).to_contain_text("1 из 2")
        if os.getenv("CRM_DAILY_METRICS_SCREENSHOT"):
            page.screenshot(path=os.environ["CRM_DAILY_METRICS_SCREENSHOT"],full_page=True)
        for width in (1280,720,390):
            page.set_viewport_size({"width":width,"height":920})
            assert page.locator("#panel").evaluate("e=>e.scrollWidth<=e.clientWidth+1")
        page.evaluate("""()=>document.querySelector('#panel').innerHTML=
            WbAnalyticsDimensions.sellerMetricsPanel({rows:[],daily_orders:{rows:[],by_day:[]}})""")
        expect(page.locator("#panel table")).to_have_count(0)
        expect(page.locator("[data-seller-daily-orders]")).to_contain_text("не сохранены")
        assert requests==[]
        browser.close()
