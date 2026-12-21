"""Seller aggregates remain separate from CRM orders and respect the selected period."""
import json
from datetime import datetime
import os
from pathlib import Path
import pytest
from app.main import app
from app.reporting import get_report_db
from app.models import SellerProductDetail
from tests.test_product_analytics import api as analytics_api, summary
from tests.test_seller_product_metrics import BODIES
from app.seller_product_metrics import normalise_metric


def test_product_analytics_exposes_funnel_without_adding_orders(analytics_api):
    before=summary(analytics_api)
    factory=app.dependency_overrides[get_report_db]()
    db=next(factory)
    try:
        for account,orders in (("zhelezoglo",6),("darashina",12)):
            facts={"nmID":100,**{kind:normalise_metric(kind,body) for kind,body in BODIES.items()}}
            facts["funnel"]["orderCount"]=orders
            db.add(SellerProductDetail(account_id=account,nm_id="100",kind="metrics",facts_json=json.dumps(facts),observed_at=datetime(2026,12,7,8)))
        db.commit()
    finally:factory.close()
    after=summary(analytics_api)
    assert after["totals"]["orders"]==before["totals"]["orders"]
    assert len(after["seller_metrics"]["rows"])==2
    selected=summary(analytics_api,account_id="zhelezoglo",category="Техника",article="100")
    assert len(selected["seller_metrics"]["rows"])==1
    assert selected["seller_metrics"]["rows"][0]["orderCount"]==6
    wrong=summary(analytics_api,period="custom",date_from="2026-12-01",date_to="2026-12-31")
    assert wrong["seller_metrics"]["rows"]==[] and wrong["seller_metrics"]["unmatched_period"]==2
    observed=[r for r in wrong["seller_metrics"]["daily_orders"]["rows"] if r["orders"] is not None]
    assert len(observed)==2
    assert all(r["orders"]==3 and r["days_without_data"]==29 and r["partial_days"]==1 for r in observed)
    day=summary(analytics_api,account_id="zhelezoglo",category="Техника",article="100",
                period="day",anchor="2026-12-07")
    daily=day["seller_metrics"]["daily_orders"]
    assert len(daily["rows"])==1 and daily["rows"][0]["orders"]==2
    assert daily["by_day"][0]["products_total"]==1
    assert day["seller_metrics"]["rows"]==[]  # A single day is not an invented funnel period.


def test_panel_periods_safe_text_and_empty_reset():
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright,expect
    root=Path(__file__).resolve().parents[1]
    script=(root/"app/static/analytics-dimensions.js").read_text(encoding="utf8")
    script=script.replace("return {display, resetPages, claimReasons};",
                          "return {display, resetPages, claimReasons, sellerMetricsPanel};")
    requests=[]
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True,executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        try:
            page=browser.new_page(viewport={"width":390,"height":850},service_workers="block")
            page.route("**/*",lambda route:(requests.append(route.request.url),route.abort())[-1])
            page.set_content('<meta charset="utf-8"><main id="panel" style="max-width:100%"></main>')
            for name in ("app.css","analytics-workspace.css"):
                page.add_style_tag(content=(root/"app/static"/name).read_text(encoding="utf8"))
            page.add_script_tag(content="""function escapeHtml(text) {
                const span=document.createElement('span');span.textContent=String(text);return span.innerHTML;
            }"""+script)
            payload={"rows":[{"account_id":"a","account_name":"Кабинет <b>тест</b>","article":"123",
                "product_name":"Товар <script>test</script>","observed_at":"2026-12-07T08:00:00",
                **BODIES["funnel"]["data"]}],"unmatched_period":2}
            page.evaluate("""data=>document.querySelector('#panel').innerHTML =
                WbAnalyticsDimensions.sellerMetricsPanel(data)""",payload)
            host=page.locator("#panel")
            host.locator("summary").click()
            expect(host).to_contain_text("01.12.2026 — 07.12.2026")
            expect(host).to_contain_text("Товар <script>test</script>")
            expect(host.locator("script")).to_have_count(0)
            expect(host.locator("b")).to_have_count(0)
            expect(host).to_contain_text("11:00")
            assert host.evaluate("e=>e.scrollWidth<=e.clientWidth+1")
            page.evaluate("""()=>document.querySelector('#panel').innerHTML =
                WbAnalyticsDimensions.sellerMetricsPanel({rows:[],unmatched_period:1})""")
            expect(host.locator("table")).to_have_count(0)
            expect(host).to_contain_text("пока не сохранён")
            assert requests==[]
        finally:browser.close()
