"""Follow the WB home-page review navigation in a temporary AdsPower tab."""

import asyncio
from collections import Counter
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

from adspower_bridge import AdsPowerLocal, _connect, cabinets
from app.config import get_settings


async def main() -> None:
    settings = get_settings()
    cabinet = next(item for item in cabinets("all") if item.account_id == "darashina")
    ads = AdsPowerLocal(settings.adspower_api_url, settings.adspower_api_key, headless=settings.adspower_start_headless)
    async with async_playwright() as playwright:
        endpoint = await ads.endpoint(cabinet.profile_id)
        if not endpoint:
            print("darashina_inactive")
            return
        browser = await _connect(playwright, endpoint)
        try:
            context = browser.contexts[0]
            before = set(context.pages)
            page = await context.new_page()
            responses: Counter[tuple[str | None, str]] = Counter()
            def seen(response) -> None:
                parsed = urlsplit(response.url)
                if parsed.hostname and "wildberries.ru" in parsed.hostname and "/api/" in parsed.path:
                    responses[(parsed.hostname, parsed.path)] += 1
            context.on("response", seen)
            try:
                await page.goto("https://seller.wildberries.ru/", wait_until="domcontentloaded", timeout=60_000)
                await page.get_by_text("Ответить на отзывы", exact=True).first.click(timeout=15_000)
                await page.wait_for_timeout(12_000)
                print("page", (urlsplit(page.url).hostname, urlsplit(page.url).path))
                print("new_pages", [(urlsplit(item.url).hostname, urlsplit(item.url).path) for item in context.pages if item not in before and item is not page])
                print("api_paths", responses.most_common(15))
            finally:
                for item in context.pages:
                    if item not in before:
                        await item.close()
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
