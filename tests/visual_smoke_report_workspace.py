"""Local-only browser smoke for report history and period summary on disposable SQLite."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen
from zoneinfo import ZoneInfo

from playwright.async_api import async_playwright
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import (Account, Chat, ManagerReport, ManagerReportOperation,
                        NegativeReviewClassification, ReviewSnapshot)


ROOT = Path(__file__).resolve().parent.parent
PORT = 8838
BASE = f"http://127.0.0.1:{PORT}"
TODAY = datetime.now(ZoneInfo("Europe/Moscow")).date()


async def check(screenshot_dir):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1440, "height": 980}, accept_downloads=True)
        errors, report_urls, period_urls = [], [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("request", lambda request: (
            report_urls.append(request.url) if "/api/reports?" in request.url else
            period_urls.append(request.url) if "/api/report-period?" in request.url else None
        ))
        try:
            await page.goto(f"{BASE}/login")
            await page.locator("#displayName").fill("Руководитель")
            await page.locator("#login").fill("boss")
            await page.locator("#password").fill("manager-long-password")
            await page.locator("#confirm").fill("manager-long-password")
            await page.locator("#authForm button").click()
            await page.locator("#settingsButton").wait_for()

            await page.goto(f"{BASE}/workspace?section=reports&account_id=zhelezoglo")
            await page.locator(".report-history-card").first.wait_for()
            assert await page.locator(".report-history-card").count() == 25
            assert "33" in await page.locator("#sourceNote").inner_text()
            await page.locator('[data-report-page="2"]').click()
            await page.locator(".report-history-card").first.wait_for()
            assert await page.locator(".report-history-card").count() == 8
            assert "Страница 2" in await page.locator("#sourceNote").inner_text()
            await page.locator('[data-report-page="1"]').click()
            await page.locator(".report-history-card").first.wait_for()

            await page.locator("#reportAdvanced summary").click()
            await page.locator('[name="q"]').fill("Блендер")
            await page.locator('[name="employee"]').fill("Мария")
            await page.locator('[name="date_from"]').fill(TODAY.isoformat())
            await page.locator('[name="date_to"]').fill(TODAY.isoformat())
            await page.locator('[name="article"]').fill("101")
            await page.locator('[name="category"]').fill("Кухня")
            await page.locator('[name="reason"]').fill("defect")
            await page.locator('[name="result"]').select_option("deleted")
            await page.locator('[name="expenses"]').select_option("yes")
            assert await page.locator("#reportHistoryExcel").get_attribute("aria-disabled") == "true"
            await page.locator('#reportHistoryFilters button[type="submit"]').click()
            await page.locator(".report-history-card").first.wait_for()
            assert await page.locator(".report-history-card").count() == 1
            assert "1. Страница" in await page.locator("#sourceNote").inner_text()
            assert await page.locator(".report-card-links a").count() == 2
            assert "feedback_id=review-1" in await page.locator(".report-card-links a").last.get_attribute("href")
            screen = parse_qs(urlparse(report_urls[-1]).query)
            excel = parse_qs(urlparse(await page.locator("#reportHistoryExcel").get_attribute("href")).query)
            assert {key: value for key, value in screen.items() if key not in {"page", "page_size"}} == excel
            async with page.expect_download() as download_info:
                await page.locator("#reportHistoryExcel").click()
            download = await download_info.value
            assert download.suggested_filename.endswith(".xlsx")
            await page.screenshot(path=str(screenshot_dir / "local_report_workspace_history.png"), full_page=True)

            await page.locator('[data-report-view="summary"]').click()
            await page.locator(".report-summary-metrics").wait_for()
            assert "33" in await page.locator(".report-summary-metric").first.inner_text()
            summary_params = parse_qs(urlparse(period_urls[-1]).query)
            excel_params = parse_qs(urlparse(await page.locator("#reportSummaryExcel").get_attribute("href")).query)
            assert summary_params == excel_params
            assert summary_params["anchor"] == [TODAY.isoformat()]
            await page.locator(".report-notes summary").click()
            await page.locator("#reportNoteText").fill("Первое дополнение")
            await page.locator('#reportNoteForm button[type="submit"]').click()
            await page.get_by_text("Дополнение сохранено в локальной CRM.").wait_for()
            assert "Первое дополнение" in await page.locator("#reportNotesList").inner_text()
            await page.locator("#reportNoteText").fill("Мой текст после конфликта")
            await page.evaluate("""async () => {
              const params = new URL(document.querySelector('#reportSummaryExcel').href).searchParams;
              const response = await fetch('/api/report-period/note?' + params, {method:'PUT',
                headers:{'Content-Type':'application/json'},
                body:JSON.stringify({text:'Другой текст', version:1})});
              if (!response.ok) throw new Error('conflict setup failed ' + response.status);
            }""")
            await page.locator('#reportNoteForm button[type="submit"]').click()
            await page.get_by_text("Запись изменили в другом окне", exact=False).wait_for()
            assert await page.locator("#reportNoteText").input_value() == "Мой текст после конфликта"
            await page.screenshot(path=str(screenshot_dir / "local_report_workspace_summary.png"), full_page=True)
            await page.locator("#reportNoteText").blur()
            assert await page.evaluate("hasOpenEditor()"), "An unsaved note blocks timed redraw after blur"
            await page.evaluate("render()")
            await page.locator(".report-summary-metrics").wait_for()
            assert await page.locator("#reportNoteText").input_value() == "Мой текст после конфликта"
            await page.locator('[data-report-view="history"]').click()
            await page.locator(".report-history-card").first.wait_for()
            assert "view=history" in page.url
            await page.locator('[data-report-view="summary"]').click()
            await page.locator(".report-summary-metrics").wait_for()
            assert await page.locator("#reportNoteText").input_value() == "Мой текст после конфликта"
            assert "view=summary" in page.url
            entered = asyncio.Event()
            release = asyncio.Event()

            async def delay_note(route):
                entered.set()
                await release.wait()
                await route.continue_()

            await page.route("**/api/report-period/note?*", delay_note)
            await page.locator(".report-notes summary").click()
            await page.locator('#reportNoteForm button[type="submit"]').click()
            await asyncio.wait_for(entered.wait(), 5)
            assert await page.evaluate("hasOpenEditor()"), "An in-flight save blocks timed redraw"
            await page.locator('[data-report-view="history"]').click()
            await page.locator(".report-history-card").first.wait_for()
            release.set()
            await page.wait_for_timeout(350)
            assert await page.locator('.report-view-tabs [data-report-view="history"].active').count() == 1
            assert await page.locator("#reportNoteStatus").count() == 0
            await page.unroute("**/api/report-period/note?*")
            await page.locator('[data-report-view="summary"]').click()
            await page.locator(".report-summary-metrics").wait_for()
            assert await page.locator("#reportNoteText").input_value() == "Мой текст после конфликта"
            await page.locator('#reportSummaryFilters [name="account"]').select_option("zhelezoglo")
            await page.locator('#reportSummaryFilters [name="period"]').select_option("custom")
            await page.locator('#reportSummaryFilters [name="date_from"]').fill(TODAY.isoformat())
            await page.locator('#reportSummaryFilters [name="date_to"]').fill(TODAY.isoformat())
            await page.locator('#reportSummaryFilters [name="employee"]').fill("Мария")
            await page.locator('#reportSummaryFilters [name="article"]').fill("101")
            assert await page.locator("#reportSummaryExcel").get_attribute("aria-disabled") == "true"
            await page.locator('#reportSummaryFilters button[type="submit"]').click()
            await page.locator(".report-summary-metrics").wait_for()
            assert "1" in await page.locator(".report-summary-metric").first.inner_text()
            assert "125,50" in await page.locator(".report-summary-metric").last.inner_text()
            summary_params = parse_qs(urlparse(period_urls[-1]).query)
            excel_params = parse_qs(urlparse(await page.locator("#reportSummaryExcel").get_attribute("href")).query)
            assert summary_params == excel_params
            assert summary_params["period"] == ["custom"]
            assert summary_params["employee"] == ["Мария"]
            async with page.expect_download() as download_info:
                await page.locator("#reportSummaryExcel").click()
            assert (await download_info.value).suggested_filename.endswith(".xlsx")
            await page.set_viewport_size({"width": 760, "height": 900})
            layout = await page.evaluate("""() => ({width:window.innerWidth, scroll:document.documentElement.scrollWidth,
              overflow:[...document.querySelectorAll('body *')].filter(el=>el.getBoundingClientRect().right>window.innerWidth+2)
                .slice(0,12).map(el=>[el.tagName,el.className,Math.round(el.getBoundingClientRect().right)])})""")
            assert layout["scroll"] <= layout["width"] + 2, layout
            await page.goto(f"{BASE}/workspace?section=reports&view=history&account_id=zhelezoglo")
            await page.locator('.report-view-tabs [data-report-view="history"].active').wait_for()
            await page.goto(f"{BASE}/workspace?section=reports&view=summary&account_id=zhelezoglo")
            await page.locator('.report-view-tabs [data-report-view="summary"].active').wait_for()
            assert not errors, errors
            print("report_workspace_browser_smoke=ok")
        finally:
            await browser.close()


def main():
    temporary = Path(tempfile.mkdtemp(prefix="wbcrm_report_ui_"))
    try:
        database = temporary / "report.db"
        engine = create_engine(f"sqlite:///{database.as_posix()}")
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            db.add_all([
                Account(id="zhelezoglo", name="Тестовый", token_env="WB_TOKEN_ZHELEZOGLO", enabled=True),
                Account(id="darashina", name="Демо", token_env="WB_TOKEN_DARASHINA", enabled=True),
            ])
            db.flush()
            for number in range(1, 35):
                day = TODAY - timedelta(days=1) if number == 34 else TODAY
                cabinet = "darashina" if number == 33 else "zhelezoglo"
                special = number == 1
                db.add(Chat(id=number, wb_chat_id=f"report-chat-{number}", account_id=cabinet,
                            article="101" if special else "202", buyer_name="Ольга" if special else f"Покупатель {number}"))
                db.add(ManagerReport(id=number, chat_id=number, account_id=cabinet,
                                     employee_name="Мария" if special else "Анна", report_date=day,
                                     product_name="Блендер" if special else f"Товар {number}",
                                     nm_id="101" if special else "202", status="complete" if special else "draft",
                                     negative_result="deleted" if special else "unresolved",
                                     review_feedback_id="review-1" if special else None))
            db.add(ReviewSnapshot(account_id="zhelezoglo", feedback_id="review-1", nm_id="101", rating=2,
                                  raw_json=json.dumps({"productInfo": {"category": "Кухня"}}, ensure_ascii=False)))
            db.add(NegativeReviewClassification(account_id="zhelezoglo", feedback_id="review-1",
                                                reason_codes_json='["defect"]', primary_reason_code="defect"))
            db.add(ManagerReportOperation(report_id=1, account_id="zhelezoglo", client_key="report-ui-op-1",
                                          operation_date=TODAY, operation_type="in_lk", amount_kopecks=12550))
            db.commit()
        engine.dispose()
        env = os.environ.copy()
        env.update({"APP_MODE": "demo", "DATABASE_URL": f"sqlite:///{database.as_posix()}",
                    "HOST": "127.0.0.1", "PORT": str(PORT), "BACKUP_ENABLED": "false",
                    "ENABLE_INTERNAL_WB_CAPTURE": "false", "WB_TOKEN_ZHELEZOGLO": "",
                    "WB_TOKEN_DARASHINA": "", "WB_TOKEN_POBEDA": ""})
        log_path = temporary / "server.log"
        with log_path.open("w", encoding="utf-8") as log:
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            process = subprocess.Popen([sys.executable, "-m", "app.main"], cwd=ROOT, env=env,
                                       stdout=log, stderr=subprocess.STDOUT, creationflags=flags)
            try:
                for _ in range(80):
                    try:
                        with urlopen(f"{BASE}/api/health", timeout=1):
                            break
                    except Exception as exc:
                        if process.poll() is not None:
                            raise RuntimeError(f"Test server exited: {log_path.read_text(encoding='utf-8')}") from exc
                        time.sleep(0.25)
                else:
                    raise RuntimeError(f"Test server did not start: {log_path.read_text(encoding='utf-8')}")
                asyncio.run(check(ROOT))
            finally:
                process.terminate()
                process.wait(timeout=10)
        print(f"screenshots={ROOT / 'local_report_workspace_history.png'};{ROOT / 'local_report_workspace_summary.png'}")
    finally:
        for attempt in range(20):
            try:
                shutil.rmtree(temporary)
                break
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.25)


if __name__ == "__main__":
    main()
