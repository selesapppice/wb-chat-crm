"""Manual browser check on an isolated local SQLite DB; no WB/server traffic."""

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
DATABASE = ROOT / "_report_smoke.db"
PORT = 8813


def seed():
    engine = create_engine(f"sqlite:///{DATABASE.as_posix()}")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id="zhelezoglo", name="ИП Тестовый Б. Б.", token_env="WB_TOKEN_ZHELEZOGLO", enabled=True))
        db.flush()
        db.add(Chat(account_id="zhelezoglo", wb_chat_id="local-smoke-1", buyer_name="Тестовый покупатель",
                    product="Блендер", article="123456789", preview="Локальная проверка формы", is_demo=False))
        db.commit()
    engine.dispose()


async def check():
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1440, "height": 900})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.goto(f"http://127.0.0.1:{PORT}/?account_id=zhelezoglo&chat_id=1")
        await page.locator("#conversationContent").wait_for(state="visible")
        await page.get_by_role("button", name="Создать отчёт", exact=True).click()
        await page.locator('#reportForm [name="employee_name"]').fill("Мария")
        await page.locator('#reportForm [name="return_channel"]').select_option("outside_lk")
        await page.locator('#reportForm [name="return_phone"]').fill("+70000000000")
        await page.locator('#reportForm [name="amount_rub"]').fill("1500")
        await page.locator('#reportForm [name="comment"]').fill("Проверили обращение")
        await page.locator("#reportSaveState").get_by_text("Черновик сохранён", exact=False).wait_for(timeout=15000)
        await page.locator("#completeReport").click()
        await page.locator("#reportSaveState").get_by_text("Отчёт завершён", exact=False).wait_for(timeout=15000)
        await page.goto(f"http://127.0.0.1:{PORT}/workspace?section=reports&account_id=zhelezoglo")
        await page.get_by_text("Мария", exact=True).wait_for(timeout=15000)
        await page.locator("#reportEmployeeFilter").fill("Другой")
        await page.get_by_text("Отчётов пока нет").wait_for(timeout=15000)
        await page.locator("#reportEmployeeFilter").fill("Мария")
        await page.get_by_text("Мария", exact=True).wait_for(timeout=15000)
        await page.goto(f"http://127.0.0.1:{PORT}/workspace?section=analytics&account_id=zhelezoglo")
        await page.get_by_role("heading", name="Работа сотрудников").wait_for(timeout=15000)
        await page.get_by_role("columnheader", name="Отзывы с ID").wait_for(timeout=15000)
        await page.get_by_text("Мария", exact=True).wait_for(timeout=15000)
        await page.goto(f"http://127.0.0.1:{PORT}/workspace?section=reports&account_id=zhelezoglo")
        await page.get_by_role("link", name="Открыть отчёт в чате").click()
        await page.locator("#reportForm").wait_for(state="visible", timeout=15000)
        assert await page.locator('#reportForm [name="employee_name"]').input_value() == "Мария"
        assert not errors, errors
        print("report_ui_smoke=ok")
        await browser.close()


def main():
    for suffix in ("", "-wal", "-shm", ".crm.lock"):
        (ROOT / f"_report_smoke.db{suffix}").unlink(missing_ok=True)
    seed()
    env = os.environ.copy()
    env.update({"APP_MODE": "live", "DATABASE_URL": f"sqlite:///{DATABASE.as_posix()}",
                "HOST": "127.0.0.1", "PORT": str(PORT), "ENABLE_INTERNAL_WB_CAPTURE": "false", "BACKUP_ENABLED": "false",
                "WB_TOKEN_ZHELEZOGLO": "", "WB_TOKEN_DARASHINA": ""})
    process = subprocess.Popen([sys.executable, "-m", "app.main"], cwd=ROOT, env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                with urlopen(f"http://127.0.0.1:{PORT}/api/workspace/meta", timeout=1):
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
            path = ROOT / f"_report_smoke.db{suffix}"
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
