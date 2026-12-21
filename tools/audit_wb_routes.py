"""Read visible WB navigation route names from already open AdsPower tabs."""

import asyncio
import json
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

from adspower_bridge import AdsPowerLocal, _connect, cabinets
from app.config import get_settings


async def main() -> None:
    settings = get_settings()
    ads = AdsPowerLocal(settings.adspower_api_url, settings.adspower_api_key, headless=settings.adspower_start_headless)
    async with async_playwright() as playwright:
        for cabinet in cabinets("all"):
            endpoint = await ads.endpoint(cabinet.profile_id)
            if not endpoint:
                continue
            browser = await _connect(playwright, endpoint)
            try:
                pages = [page for context in browser.contexts for page in context.pages
                         if urlsplit(page.url).hostname == "seller.wildberries.ru"]
                found = set()
                for page in pages:
                    if urlsplit(page.url).path == "/":
                        lines = [line.strip()[:80] for line in (await page.locator("body").inner_text()).splitlines()
                                 if any(word in line.casefold() for word in ("отзыв", "вопрос", "обратн"))]
                        print(cabinet.account_id, "home_navigation_text", json.dumps(lines[:25], ensure_ascii=True))
                    anchors = await page.locator("a[href]").evaluate_all(
                        "nodes => nodes.map(n => [n.getAttribute('href'), (n.innerText || '').trim().slice(0, 60)])"
                    )
                    for href, label in anchors:
                        parsed = urlsplit(href or "")
                        path = parsed.path
                        if any(word in (path + label).casefold() for word in ("отзыв", "возврат", "жалоб", "feedback", "claim")):
                            found.add((path, label))
                print(cabinet.account_id, "routes", json.dumps(sorted(found), ensure_ascii=True))
            finally:
                await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
