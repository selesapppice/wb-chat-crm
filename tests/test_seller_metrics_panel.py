"""Seller aggregates remain separate from CRM orders and respect the selected period."""
import json
from datetime import datetime
from workspace_layout_fixture import ui as ui
from visual_smoke_analytics_dimensions import product_data
from app.main import app
from app.reporting import get_report_db
from app.models import SellerProductDetail
from tests import test_product_analytics
from tests.test_product_analytics import summary
from tests.test_seller_product_metrics import BODIES
from app.seller_product_metrics import normalise_metric

analytics_api = test_product_analytics.api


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


def test_panel_periods_safe_text_and_empty_reset(ui):
    payload = {"rows": [{"account_id": "test-0", "account_name": "Кабинет <b>тест</b>", "article": "123",
                         "product_name": "Товар <script>test</script>", "observed_at": "2026-12-07T08:00:00",
                         **BODIES["funnel"]["data"]}], "unmatched_period": 2}

    def products(route):
        if route.request.method != "GET":
            return route.fallback()
        route.fulfill(json=dict(product_data({}), seller_metrics=payload))

    ui.route("http://layout.test/api/analytics/products?*", products)
    for rows in (payload["rows"], []):
        payload["rows"] = rows
        ui.set_viewport_size({"width":390, "height":850})
        ui.goto("http://layout.test/workspace?section=analytics&panel=products&account_id=test-0")
        host = ui.locator("[data-an-main]")
        host.locator(".an-lead").wait_for()
        assert not host.locator("[data-seller-metrics], [data-seller-daily-orders], script").count()
        assert "Воронка товаров WB" not in host.inner_text()
        assert "Товар <script>test</script>" not in host.inner_text()
        assert host.evaluate("e => e.scrollWidth <= e.clientWidth+1")
