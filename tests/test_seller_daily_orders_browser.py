"""The products view omits seller daily coverage, including partial data."""
import os

from workspace_layout_fixture import ui as ui
from visual_smoke_analytics_dimensions import product_data


def test_daily_panel_unknown_zero_partial_conflicts_and_clear(ui):
    sample=dict(product_name="<b>Товар</b>",article="123",account_name="Учебный",
                date_from="2026-12-07",date_to="2026-12-07",orders=0,days_with_data=1,
                expected_days=1,days_without_data=0,partial_days=1,conflicting_days=0,
                observed_at="2026-12-07T08:00:00")
    second=dict(sample,article="456",product_name="Нет истории",orders=None,days_with_data=0,
                days_without_data=1,partial_days=0,conflicting_days=1,observed_at=None)
    payload=dict(rows=[],daily_orders=dict(rows=[sample,second],by_day=[
        dict(date="2026-12-07",orders=0,products_with_data=1,products_total=2,partial_products=1)],
        invalid_records=1))

    def products(route):
        if route.request.method != "GET":
            return route.fallback()
        route.fulfill(json=dict(product_data({}), seller_metrics=payload))

    ui.route("http://layout.test/api/analytics/products?*", products)
    path = "/workspace?section=analytics&panel=products&account_id=test-0"
    for width in (1280, 720, 390):
        ui.set_viewport_size({"width":width, "height":920})
        ui.goto("http://layout.test"+path)
        panel = ui.locator("[data-an-main]")
        panel.locator(".an-lead").wait_for()
        assert not panel.locator("[data-seller-daily-orders], [data-seller-metrics]").count()
        assert "Заказы по дням из кабинета WB" not in panel.inner_text()
        assert "<b>Товар</b>" not in panel.inner_text()
        assert panel.evaluate("e => e.scrollWidth <= e.clientWidth+1")
    if os.getenv("CRM_DAILY_METRICS_SCREENSHOT"):
        ui.screenshot(path=os.environ["CRM_DAILY_METRICS_SCREENSHOT"], full_page=True)
