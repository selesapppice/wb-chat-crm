"""Inspect order-feed date presets in a temporary Железогло tab."""

import asyncio
import re
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

from adspower_bridge import AdsPowerLocal, _connect, cabinets
from app.config import get_settings


async def main() -> None:
    settings = get_settings()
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
            page = await browser.contexts[0].new_page()
            try:
                await page.goto("https://seller.wildberries.ru/content-analytics/order-feed",
                                wait_until="domcontentloaded", timeout=60_000)
                await page.wait_for_timeout(8_000)
                print("initial_page", urlsplit(page.url).path)
                current = page.get_by_text(re.compile(r"\d{2}\.\d{2}\.\d{4}\s*-\s*\d{2}\.\d{2}\.\d{4}"))
                print("date_control_count", await current.count())
                if await current.count() == 0:
                    inputs = await page.locator("input").evaluate_all("""els => els.map(el => ({
                      type: el.type, placeholder: el.placeholder || '',
                      value: (el.value || '').slice(0, 60),
                      visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
                    }))""")
                    print("visible_inputs", [item for item in inputs if item["visible"]][:20])
                    current = page.locator("input[type=text]").filter(visible=True)
                    if await current.count() == 0:
                        print("calendar_control_unavailable")
                        return
                calendar_button = page.locator("button[class*='Date-input__icon-button']")
                print("calendar_button_count", await calendar_button.count())
                await calendar_button.first.click(timeout=15_000)
                await page.wait_for_timeout(1_000)
                await page.screenshot(path="order_calendar_probe_20261205.png")
                month_button = page.get_by_role("button", name="Месяц", exact=True)
                print("month_button_count", await month_button.count())
                if await month_button.count():
                    await month_button.click()
                    await page.locator("input[type=text]").nth(1).fill("05.10.2026")
                    await page.locator("input[type=text]").nth(2).fill("04.11.2026")
                    await page.locator("input[type=text]").nth(2).press("Tab")
                    dates = await page.locator("input[type=text]").evaluate_all("els => els.map(el => el.value)")
                    print("selected_dates", dates[:3])
                    print("calendar_text", (await page.locator("[class*='Date-picker'],[class*='DatePicker']").all_text_contents())[:3])
                    print("save_enabled", await page.get_by_role("button", name="Сохранить", exact=True).is_enabled())
                    await page.screenshot(path="order_calendar_invalid_20261205.png")
                    if not await page.get_by_role("button", name="Сохранить", exact=True).is_enabled():
                        return
                    async with page.expect_response(lambda response: "/order-feed/orders" in response.url, timeout=30_000) as pending:
                        await page.get_by_role("button", name="Сохранить", exact=True).click()
                    response = await pending.value
                    payload = await response.json()
                    print("feed_status", response.status)
                    print("response_keys", sorted(payload.keys()) if isinstance(payload, dict) else type(payload).__name__)
                    if isinstance(payload, dict):
                        data = payload.get("data")
                        print("data_keys", sorted(data.keys()) if isinstance(data, dict) else type(data).__name__)
                        if isinstance(data, dict):
                            print("data_counts", {key: (len(value) if isinstance(value, list) else value)
                                                  for key, value in data.items() if isinstance(value, (list, int, bool))})
                            print("page_info_keys", sorted(data.get("pageInfo", {}).keys()) if isinstance(data.get("pageInfo"), dict) else "absent")
                            print("page_info", data.get("pageInfo"))
                        print("response_counts", {key: (len(value) if isinstance(value, list) else value)
                                                  for key, value in payload.items()
                                                  if key.lower() in ("orders", "items", "total", "hasmore", "has_more", "nextcursor")})
                controls = await page.locator("button,[role=button],input").evaluate_all("""els => els.map(el => ({
                  tag: el.tagName,
                  type: el.getAttribute('type') || '',
                  text: (el.textContent || el.getAttribute('aria-label') || el.getAttribute('placeholder') || '').trim().replace(/\\s+/g,' ').slice(0, 80),
                  visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
                }))""")
                print("page", urlsplit(page.url).path)
                print("date_options", [(item["tag"], item["type"], item["text"]) for item in controls
                                       if item["visible"] and item["text"] and any(word in item["text"].casefold() for word in
                                          ("недел", "месяц", "дней", "период", "примен", "сегодня", "вчера", "сброс", "ноябр", "октябр"))][:35])
            finally:
                await page.close()
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
