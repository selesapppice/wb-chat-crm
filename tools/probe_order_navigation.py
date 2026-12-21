"""Read order-feed navigation labels in a temporary Железогло seller tab."""

import asyncio
import os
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
            context = browser.contexts[0]
            page = await context.new_page()
            try:
                await page.goto("https://seller.wildberries.ru/", wait_until="domcontentloaded", timeout=60_000)
                await page.wait_for_timeout(5_000)
                controls = await page.locator("a,button,[role=button]").evaluate_all("""els => els.map(el => ({
                  tag: el.tagName,
                  text: (el.textContent || el.getAttribute('aria-label') || '').trim().replace(/\\s+/g,' ').slice(0, 100),
                  href: el.href || '',
                  visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
                }))""")
                for item in controls:
                    if item["visible"] and any(word in item["text"].casefold() for word in ("заказ", "аналит", "лент", "воронк")):
                        target = urlsplit(item["href"])
                        print(item["tag"], item["text"], target.hostname, target.path)
                print("page", urlsplit(page.url).path)
                await page.get_by_role("button", name="Поставки и заказы").first.click(timeout=15_000)
                await page.wait_for_timeout(1_000)
                lines = [line.strip() for line in (await page.locator("body").inner_text()).splitlines()]
                print("order_menu_lines", [line[:80] for line in lines if line and any(word in line.casefold() for word in
                      ("заказ", "fbs", "dbs", "поставк", "возврат"))][:35])
                for label in ("Заказы", "Активные заказы", "Маркетплейс (FBS)", "Витрина (DBS)"):
                    matches = page.get_by_text(label, exact=True)
                    print("target", label, "count", await matches.count())
                    if await matches.count():
                        print("target_nodes", await matches.evaluate_all("""els => els.slice(0,5).map(el => ({
                          tag:el.tagName, role:el.getAttribute('role'), href:el.getAttribute('href'),
                          parentTag:el.parentElement?.tagName, parentHref:el.parentElement?.getAttribute('href'),
                          parentText:(el.parentElement?.textContent||'').trim().slice(0,100)
                        }))"""))
                seen = []
                def record(response):
                    parsed = urlsplit(response.url)
                    if parsed.hostname and parsed.hostname.endswith("wildberries.ru") and any(
                        term in parsed.path.casefold() for term in ("order", "zakaz", "purchase")
                    ):
                        item = (parsed.hostname, parsed.path, response.status)
                        if item not in seen:
                            seen.append(item)
                page.on("response", record)
                target = os.environ.get("WB_ORDER_MENU_TARGET", "Активные заказы")
                if target not in {"Активные заказы", "Маркетплейс (FBS)", "Витрина (DBS)"}:
                    raise ValueError("unsupported_read_only_target")
                await page.get_by_text(target, exact=True).click(timeout=15_000)
                await page.wait_for_timeout(5_000)
                print("orders_page", urlsplit(page.url).hostname, urlsplit(page.url).path)
                print("orders_responses", seen[:25])
                print("browser_pages", [(urlsplit(tab.url).hostname, urlsplit(tab.url).path)
                      for tab in context.pages])
                menu = await page.locator("a,button,[role=menuitem]").evaluate_all("""els => els.map(el => ({
                  text: (el.textContent || el.getAttribute('aria-label') || '').trim().replace(/\\s+/g,' ').slice(0, 100),
                  href: el.href || '',
                  visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
                }))""")
                for item in menu:
                    if item["visible"] and any(word in item["text"].casefold() for word in ("заказ", "лент", "воронк", "аналит", "продаж")):
                        target = urlsplit(item["href"])
                        print("menu", item["text"], target.hostname, target.path)
            finally:
                await page.close()
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
