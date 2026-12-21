"""Manual local-only browser smoke: no WB actions, no external server."""

import asyncio
from pathlib import Path

from playwright.async_api import async_playwright


async def main():
    out = Path(__file__).resolve().parent.parent / "local_analytics_smoke.png"
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.goto("http://127.0.0.1:8812/workspace?section=analytics", wait_until="domcontentloaded")
        await page.locator(".metric").first.wait_for(timeout=15000)
        assert await page.get_by_text("Статусы жалоб на отзывы").count() == 1
        assert await page.get_by_text("Причины заявок на возврат").count() == 1
        assert await page.get_by_text("Статусы сохранённой ленты заказов").count() == 1
        assert await page.get_by_text("Коды статусов заявок на возврат").count() == 1
        assert await page.get_by_role("columnheader", name="Заявки F12").count() == 1
        assert await page.get_by_text("Средняя оценка по неделям").count() == 1
        await page.locator("#dateFromFilter").fill("2026-12-01")
        await page.locator("#dateToFilter").fill("2026-12-04")
        await page.wait_for_function("document.querySelector('.metric strong')?.textContent?.trim() === '12'")
        assert await page.locator(".metric").first.locator("strong").inner_text() == "12"
        more = page.locator(".analytics-more")
        assert not await more.get_attribute("open")
        await more.locator("summary").click()
        assert await more.locator(".metric").first.is_visible()
        await more.locator("summary").click()
        await page.screenshot(path=str(out), full_page=True)
        print({"title": await page.locator("#pageTitle").inner_text(),
               "metrics": await page.locator(".metric").count(),
               "ratings_table": await page.get_by_text("Рейтинг товаров WB API").count(),
               "js_errors": errors, "screenshot": str(out)})
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
