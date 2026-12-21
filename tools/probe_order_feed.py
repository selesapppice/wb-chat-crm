"""Read only metadata of the order-feed Fetch response in Железогло."""

import asyncio
import json
import os
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

from adspower_bridge import AdsPowerLocal, _connect, _supplier_id, cabinets
from app.config import get_settings
from app.account_registry import expected_supplier_id
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from app.models import OrderSnapshot


async def main() -> None:
    settings = get_settings()
    if set(settings.active_account_ids) != {"zhelezoglo"} or settings.can_send_messages:
        raise ValueError("readonly_pilot_required")
    engine = create_engine("sqlite:///file:D:/WB_CRM/Data/crm_chats.db?mode=ro&uri=true")
    with Session(engine) as db:
        expected = expected_supplier_id(db, "zhelezoglo")
        links = list(db.execute(select(OrderSnapshot.rid, OrderSnapshot.order_id).where(OrderSnapshot.account_id == "zhelezoglo")))
        known_rids = {str(rid) for rid, _ in links if rid}
        known_order_ids = {str(oid) for _, oid in links if oid}
    engine.dispose()
    if not expected:
        raise ValueError("binding_required")
    cabinet = cabinets("zhelezoglo")[0]
    ads = AdsPowerLocal(settings.adspower_api_url, settings.adspower_api_key,
                        headless=settings.adspower_start_headless)
    endpoint = await ads.endpoint(cabinet.profile_id)
    if not endpoint:
        print("zhelezoglo_inactive")
        return
    async with async_playwright() as playwright:
        browser = await _connect(playwright, endpoint)
        try:
            if len(browser.contexts) != 1:
                raise ValueError("ambiguous_browser_context")
            context = browser.contexts[0]
            page = await context.new_page()
            shapes = []
            observed_requests = []

            async def shape(response, request_body=None) -> None:
                try:
                    payload = json.loads(await response.body())
                    data = payload.get("data", {}) if isinstance(payload, dict) else {}
                    orders = data.get("orders", []) if isinstance(data, dict) else []
                    request = request_body if request_body is not None else response.request.post_data_json
                    period = request.get("currentPeriod") if isinstance(request, dict) else None
                    shapes.append({
                        "count": len(orders) if isinstance(orders, list) else None,
                        "has_cursor": bool(data.get("pageInfo", {}).get("cursor")),
                        "request_keys": sorted(request) if isinstance(request, dict) else [],
                        "period_type": type(period).__name__,
                        "period_keys": sorted(period) if isinstance(period, dict) else [],
                        "period_dates": {key: str(period.get(key))[:10] for key in ("start", "end")}
                        if isinstance(period, dict) else {},
                        "period_value": period if isinstance(period, str) and len(period) < 40 else None,
                        "request_limit": request.get("limit") if isinstance(request, dict) else None,
                        "first_keys": sorted(orders[0]) if orders and isinstance(orders[0], dict) else [],
                        "order_keys": sorted(orders[0].get("order", {})) if orders and isinstance(orders[0], dict) else [],
                        "exact_rid_matches": sum(str(row.get("order", {}).get("id")) in known_rids for row in orders),
                        "exact_order_id_matches": sum(str(row.get("order", {}).get("id")) in known_order_ids for row in orders),
                        "order_id_shapes": sorted({(type(row.get("order", {}).get("id")).__name__, len(str(row.get("order", {}).get("id")))) for row in orders}),
                        "price_shape": sorted(orders[0]["order"]["price"]) if orders and isinstance(orders[0].get("order", {}).get("price"), dict) else type(orders[0].get("order", {}).get("price")).__name__ if orders else None,
                        "product_keys": sorted(orders[0].get("product", {})) if orders and isinstance(orders[0], dict) else [],
                        "feedback_ratings": sorted({str(row.get("product", {}).get("feedbackRating")) for row in orders}),
                        "product_ratings": sorted({str(row.get("product", {}).get("productRating")) for row in orders}),
                        "photo_hosts": sorted({urlsplit(str(row.get("product", {}).get("photoURL") or "")).hostname for row in orders
                                               if row.get("product", {}).get("photoURL")}),
                        "photo_query_present": any(bool(urlsplit(str(row.get("product", {}).get("photoURL") or "")).query) for row in orders),
                        "photo_present": sum(bool(row.get("product", {}).get("photoURL")) for row in orders),
                        "photo_extensions": sorted({urlsplit(str(row.get("product", {}).get("photoURL") or "")).path.rsplit(".", 1)[-1]
                                                    for row in orders if row.get("product", {}).get("photoURL")}),
                    })
                except Exception as exc:
                    shapes.append({"error_type": type(exc).__name__})

            def observed(response) -> None:
                parsed = urlsplit(response.url)
                if parsed.hostname == "seller-content.wildberries.ru" and parsed.path.endswith("/api/v1/order-feed/orders"):
                    observed_requests.append(response.request)
                    asyncio.create_task(shape(response))

            context.on("response", observed)
            try:
                await page.goto("https://seller.wildberries.ru/", wait_until="domcontentloaded", timeout=45000)
                if (await _supplier_id(context, page)).strip().lower() != expected.strip().lower():
                    raise ValueError("cabinet_mismatch")
                await page.goto("https://seller.wildberries.ru/content-analytics/order-feed",
                                wait_until="domcontentloaded", timeout=60_000)
                await page.wait_for_timeout(8_000)
                if (await _supplier_id(context, page)).strip().lower() != expected.strip().lower():
                    raise ValueError("cabinet_mismatch")
                if os.environ.get("WB_PROBE_OLD_FEED") == "1" and observed_requests:
                    original = observed_requests[0]
                    body = original.post_data_json
                    if original.method != "POST" or not isinstance(body.get("currentPeriod"), dict):
                        raise ValueError("unexpected_observed_contract")
                    for key, day in (("start", "2025-12-02"), ("end", "2025-12-08")):
                        value = body["currentPeriod"].get(key)
                        if not isinstance(value, str) or len(value) < 10:
                            raise ValueError("unexpected_period_shape")
                        body["currentPeriod"][key] = day + value[10:]
                    headers = {k:v for k,v in (await original.all_headers()).items()
                               if k in {"authorizev3", "root-version", "wb-seller-lk", "content-type", "accept"}}
                    response = await context.request.post(original.url, data=body, headers=headers,
                                                          max_redirects=0, timeout=30000)
                    if (await _supplier_id(context, page)).strip().lower() != expected.strip().lower():
                        raise ValueError("cabinet_mismatch")
                    print("old_period_http", response.status)
                    if response.status == 200:
                        await shape(response, body)
                    elif response.status == 400:
                        error = await response.json()
                        print("old_period_error_fields", sorted(error) if isinstance(error, dict) else type(error).__name__)
                        if isinstance(error, dict):
                            for key in ("errorText", "message", "detail", "error"):
                                value = error.get(key)
                                if isinstance(value, str) and len(value) <= 300 and any(term in value.lower() for term in ("period", "date", "период", "дат")):
                                    print("old_period_constraint", value)
                print("page", urlsplit(page.url).path)
                print("feed_shapes", shapes)
                controls = await page.locator("button,input,[role=button]").evaluate_all("""els => els.map(el => ({
                  tag: el.tagName,
                  type: el.getAttribute('type') || '',
                  text: (el.textContent || el.getAttribute('aria-label') || el.getAttribute('placeholder') || '').trim().replace(/\\s+/g,' ').slice(0, 80),
                  visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
                }))""")
                print("period_controls", [(item["tag"], item["type"], item["text"]) for item in controls
                                          if item["visible"] and any(word in item["text"].casefold() for word in
                                                                     ("период", "недел", "месяц", "дата", "диапазон", "дней", "сегодня"))][:25])
                lines = [line.strip() for line in (await page.locator("body").inner_text()).splitlines()]
                print("date_labels", [line[:80] for line in lines if line and any(word in line.casefold() for word in
                                     ("ноябр", "декабр", "недел", "месяц", "выбрать период", "за всё время"))][:30])
                if os.environ.get("WB_PROBE_SCREENSHOT") == "1":
                    await page.screenshot(path="order_feed_probe_20261205.png", full_page=False)
            finally:
                context.remove_listener("response", observed)
                await page.close()
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
