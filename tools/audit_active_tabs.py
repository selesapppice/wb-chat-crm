"""List host/path of active AdsPower tabs without URLs, cookies, or content."""

import asyncio
import argparse
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

from adspower_bridge import AdsPowerLocal, _connect, cabinets
from app.config import get_settings


async def main(account: str = "zhelezoglo") -> None:
    settings = get_settings()
    ads = AdsPowerLocal(settings.adspower_api_url, settings.adspower_api_key, headless=settings.adspower_start_headless)
    async with async_playwright() as playwright:
        for cabinet in cabinets(account):
            endpoint = await ads.endpoint(cabinet.profile_id)
            if not endpoint:
                print(cabinet.account_id, "inactive")
                continue
            browser = await _connect(playwright, endpoint)
            try:
                pages = []
                for context in browser.contexts:
                    for page in context.pages:
                        parsed = urlsplit(page.url)
                        pages.append((parsed.hostname, parsed.path))
                print(cabinet.account_id, pages)
            finally:
                await browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", default="zhelezoglo", choices=("zhelezoglo", "darashina", "pobeda"))
    asyncio.run(main(parser.parse_args().account))
