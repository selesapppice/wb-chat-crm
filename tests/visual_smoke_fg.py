"""Local-only visual check of full Seller F/G beside the CRM sample."""

import asyncio
from pathlib import Path

from playwright.async_api import async_playwright, expect


async def main() -> None:
    out = Path(__file__).resolve().parent.parent / "local_fg_smoke.png"
    trend_out = Path(__file__).resolve().parent.parent / "local_fg_trend_smoke.png"
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page(viewport={"width": 1440, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto("http://127.0.0.1:8812/workspace?section=analytics&account_id=zhelezoglo",
                            wait_until="domcontentloaded")
            await page.get_by_role("button", name="Товары", exact=True).click()
            heading = page.get_by_role("heading", name="Отзывы Seller по товарам · F и G")
            await heading.wait_for()
            card = heading.locator("xpath=..")
            api = await page.request.get("http://127.0.0.1:8812/api/analytics/products/fg?account_id=zhelezoglo&period=all&page_size=25")
            data = await api.json()
            complete = [p for p in data["items"] if p["full"]]
            assert complete, "No completed Seller scans in this cabinet"
            def read_count(value):
                return int("".join(value.split()))
            assert read_count(await card.locator("[data-fg-total]").inner_text()) == data["totals"]["total_count"]
            assert read_count(await card.locator("[data-fg-counted]").inner_text()) == data["totals"]["counted_count"]
            sku = complete[0]["nm_id"]
            await expect(card.locator("tbody tr")).to_have_count(len(data["items"]))
            categories = card.get_by_label("Категория", exact=True)
            if await categories.locator("option").count() > 2:
                async with page.expect_response(lambda r: "/api/analytics/products/fg?" in r.url) as received:
                    await categories.select_option(index=1)
                selected = await (await received.value).json()
                await expect(card.locator("tbody tr")).to_have_count(len(selected["items"]))
                async with page.expect_response(lambda r: "/api/analytics/products/fg?" in r.url):
                    await categories.select_option(index=0)
            async with page.expect_response(lambda r: "/api/analytics/products/fg?" in r.url):
                await card.get_by_label("Товар или артикул").fill(sku)
            await card.locator(f'[data-fg-trend="{sku}"]').click()
            trend = card.locator(".fg-trend-panel")
            await trend.get_by_role("heading", name=f"Артикул {sku}").wait_for()
            await trend.screenshot(path=str(trend_out))
            async with page.expect_response(lambda r: "/api/analytics/products/fg?" in r.url):
                await card.get_by_label("Товар или артикул").fill("")
            await expect(card.locator("tbody tr")).to_have_count(len(data["items"]))
            await card.screenshot(path=str(out))
            assert not errors, errors
            print({"rows": await card.locator("tbody tr:not(.fg-detail-row)").count(),
                   "js_errors": errors, "screenshot": str(out), "trend_screenshot": str(trend_out)})
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
