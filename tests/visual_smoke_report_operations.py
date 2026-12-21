"""Disposable localhost browser check for multiple report operations and history."""

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import urlopen

from playwright.async_api import async_playwright
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, Chat


ROOT = Path(__file__).resolve().parent.parent
DATABASE = ROOT / "_report_operations_smoke.db"
PORT = 8815


async def check() -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page(viewport={"width": 1440, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            failures: list[str] = []
            page.on("response", lambda response: failures.append(f"{response.status} {response.url.split('?')[0]}") if response.status >= 400 else None)
            page.on("dialog", lambda dialog: asyncio.create_task(dialog.accept()))
            await page.goto(f"http://127.0.0.1:{PORT}/?account_id=zhelezoglo&chat_id=1")
            await page.locator("#conversationContent").wait_for(state="visible")
            await page.get_by_role("button", name="Создать отчёт", exact=True).click()
            try:
                await page.locator("#reportForm").wait_for(state="visible", timeout=6000)
            except Exception as exc:
                raise AssertionError(f"report form did not open: {failures}, {errors}, toast={await page.locator('#toast').inner_text()}") from exc
            await page.locator('#reportForm input[name="employee_name"]').fill("Тестовый менеджер")
            await page.locator("#addReportOperation").click()
            form = page.locator("#reportOperationForm")
            await form.locator('[name="operation_date"]').fill("2026-12-05")
            await form.locator('[name="amount_rub"]').fill("1500")
            await form.locator('[name="return_request_number"]').fill("REQ-1")
            await form.locator('#saveReportOperation').click()
            await page.locator("#reportOperationsList .report-operation-item").first.wait_for()

            await page.locator("#addReportOperation").click()
            await form.locator('[name="operation_date"]').fill("2026-12-05")
            await form.locator('[name="operation_type"]').select_option("outside_lk")
            await form.locator('[name="amount_rub"]').fill("700")
            await form.locator('[name="return_phone"]').fill("70000000000")
            await form.locator('#saveReportOperation').click()
            try:
                await page.wait_for_function("document.querySelectorAll('#reportOperationsList .report-operation-item').length === 2", timeout=6000)
            except Exception as exc:
                raise AssertionError(f"second operation did not appear: {failures}, {errors}, state={await page.locator('#reportOperationState').inner_text()}") from exc
            first = page.locator("#reportOperationsList .report-operation-item", has_text="REQ-1")
            await first.locator("[data-edit-operation]").click()
            await form.locator('[name="amount_rub"]').fill("1600")
            await form.locator('#saveReportOperation').click()
            first = page.locator("#reportOperationsList .report-operation-item", has_text="REQ-1")
            await first.get_by_text("1\u00a0600", exact=False).wait_for()

            second = page.locator("#reportOperationsList .report-operation-item", has_text="Возврат вне ЛК WB")
            await second.locator("[data-void-operation]").click()
            await second.locator(".report-operation-meta", has_text="Аннулирована").wait_for()
            assert await page.locator("#reportOperationsList .report-operation-item").count() == 2

            await page.locator("#reportHistory").evaluate("node => node.open = true")
            await page.locator("#reportHistoryList", has_text="Операция исправлена").wait_for()
            screenshot = ROOT / "local_report_operations_smoke.png"
            await page.locator("#reportModal .manager-report-modal").screenshot(path=str(screenshot))
            await page.locator('#reportModal [data-close="reportModal"]').click()
            await page.locator("#reportButton").click()
            await page.locator("#reportOperationsList .report-operation-item").nth(1).wait_for()
            operation = await first.get_attribute("data-operation-id")
            report = await page.locator("#chatReportList [data-report-id]").first.get_attribute("data-report-id")
            await page.goto(f"http://127.0.0.1:{PORT}/?account_id=zhelezoglo&chat_id=1&report_id={report}&operation_id={operation}")
            await page.locator(f'#reportOperations [data-operation-id="{operation}"]:focus').wait_for()
            assert not errors, errors
            print(f"report_operations_ui_smoke=ok screenshot={screenshot}")
        finally:
            await browser.close()


def main() -> None:
    for suffix in ("", "-wal", "-shm", ".crm.lock"):
        (ROOT / f"_report_operations_smoke.db{suffix}").unlink(missing_ok=True)
    engine = create_engine(f"sqlite:///{DATABASE.as_posix()}")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id="zhelezoglo", name="Тестовый", token_env="WB_TOKEN_ZHELEZOGLO", enabled=True))
        db.flush()
        db.add(Chat(id=1, account_id="zhelezoglo", wb_chat_id="z-1", buyer_name="Тест", product="Тестовый товар", is_demo=False))
        db.commit()
    engine.dispose()
    env = os.environ.copy()
    env.update({"APP_MODE": "live", "DATABASE_URL": f"sqlite:///{DATABASE.as_posix()}", "HOST": "127.0.0.1",
                "PORT": str(PORT), "ENABLE_INTERNAL_WB_CAPTURE": "false", "BACKUP_ENABLED": "false", "WB_TOKEN_ZHELEZOGLO": "", "WB_TOKEN_DARASHINA": ""})
    process = subprocess.Popen([sys.executable, "-m", "app.main"], cwd=ROOT, env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    try:
        for _ in range(60):
            try:
                with urlopen(f"http://127.0.0.1:{PORT}/api/health", timeout=1):
                    break
            except Exception as exc:
                if process.poll() is not None:
                    raise RuntimeError("Локальный тестовый сайт завершился до запуска") from exc
                time.sleep(0.25)
        else:
            raise RuntimeError("Локальный тестовый сайт не запустился")
        asyncio.run(check())
    finally:
        process.terminate()
        process.wait(timeout=10)
        for suffix in ("", "-wal", "-shm", ".crm.lock"):
            path = ROOT / f"_report_operations_smoke.db{suffix}"
            for attempt in range(10):
                try:
                    path.unlink(missing_ok=True)
                    break
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.25)


if __name__ == "__main__":
    main()
