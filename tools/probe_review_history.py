"""Read navigation paths from the open Железогло AdsPower profile."""

import asyncio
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
            for context in browser.contexts:
                for page in context.pages:
                    current = urlsplit(page.url)
                    if not (current.hostname or "").endswith("wildberries.ru"):
                        continue
                    session = await context.new_cdp_session(page)
                    try:
                        history = await session.send("Page.getNavigationHistory")
                        paths = sorted({(urlsplit(entry["url"]).hostname,
                                         urlsplit(entry["url"]).path)
                                        for entry in history.get("entries", [])
                                        if (urlsplit(entry["url"]).hostname or "").endswith("wildberries.ru")})
                        print("page", current.hostname, current.path, "history", paths)
                    finally:
                        await session.detach()
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
