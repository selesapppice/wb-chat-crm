"""Local-only browser check of per-cabinet UI state on disposable SQLite."""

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
from app.models import Account, Chat, Message


ROOT = Path(__file__).resolve().parent.parent
DATABASE = ROOT / "_account_state_smoke.db"
PORT = 8814


async def check():
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1440, "height": 900})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.goto(f"http://127.0.0.1:{PORT}/?account_id=zhelezoglo&chat_id=1")
        await page.locator("#conversationContent").wait_for(state="visible")
        await page.locator('[data-case-tab="review"]').click()
        await page.locator("#chatList").evaluate("node => node.scrollTop = 180")
        await page.locator("#messages").evaluate("node => node.scrollTop = 120")
        await page.locator('[data-account-tab="darashina"]').click()
        await page.locator("#conversationContent").wait_for(state="visible")
        await page.locator('[data-case-tab="return"]').click()
        await page.locator('.filters button[data-filter="unread"]').click()
        await page.locator('[data-account-tab="zhelezoglo"]').click()
        await page.locator('[data-case-tab="review"].active').wait_for()
        assert await page.locator('.filters button[data-filter="all"].active').count() == 1
        await page.wait_for_function("document.querySelector('#chatList').scrollTop > 0")
        await page.wait_for_function("document.querySelector('#messages').scrollTop > 0")
        await page.locator('[data-account-tab="darashina"]').click()
        await page.locator('.filters button[data-filter="unread"].active').wait_for()
        await page.evaluate("history.replaceState(null, '', '/')")
        await page.reload()
        await page.locator('.filters button[data-filter="unread"].active').wait_for()
        assert await page.locator('[data-account-tab="darashina"][aria-selected="true"]').count() == 1
        await page.goto(f"http://127.0.0.1:{PORT}/workspace?section=reviews&account_id=darashina")
        await page.locator('[data-account-tab="darashina"][aria-selected="true"]').wait_for()
        await page.locator('[data-account-tab="zhelezoglo"]').click()
        await page.locator('[data-account-tab="zhelezoglo"][aria-selected="true"]').wait_for()
        await page.locator('[data-section="analytics"]').click()
        await page.locator('#analyticsScopeWrap:not([hidden])').wait_for()
        await page.locator('#accountSelect').select_option('all')
        await page.locator('[data-account-tab="darashina"]').click()
        assert await page.locator('#accountSelect').input_value() == 'all'
        await page.locator('[data-section="reports"]').click()
        await page.locator('.report-export-button').wait_for()
        assert 'account_id=darashina' in await page.locator('.report-export-button').get_attribute('href')
        assert not errors, errors
        print("account_state_ui_smoke=ok")
        await browser.close()


def main():
    for suffix in ("", "-wal", "-shm", ".crm.lock"):
        (ROOT / f"_account_state_smoke.db{suffix}").unlink(missing_ok=True)
    engine = create_engine(f"sqlite:///{DATABASE.as_posix()}")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([Account(id="zhelezoglo", name="Тестовый", token_env="WB_TOKEN_ZHELEZOGLO", enabled=True),
                    Account(id="darashina", name="Демо", token_env="WB_TOKEN_DARASHINA", enabled=True)])
        db.flush()
        db.add_all([Chat(id=1, account_id="zhelezoglo", wb_chat_id="z1", buyer_name="Тест Z", is_demo=False),
                    Chat(id=2, account_id="darashina", wb_chat_id="d1", buyer_name="Тест D", unread=1, is_demo=False)]
                   + [Chat(id=100 + index, account_id="zhelezoglo", wb_chat_id=f"z{index + 2}",
                           buyer_name=f"Тест Z {index}", is_demo=False) for index in range(25)]
                   + [Chat(id=200 + index, account_id="darashina", wb_chat_id=f"d{index + 2}",
                           buyer_name=f"Тест D {index}", is_demo=False) for index in range(25)])
        db.add_all([Message(account_id="zhelezoglo", chat_id=1, wb_event_id=f"msg-{index}", sender="buyer",
                            text=f"Сообщение {index}: " + "Текст обращения. " * 12) for index in range(35)])
        db.commit()
    engine.dispose()
    env = os.environ.copy()
    env.update({"APP_MODE": "live", "DATABASE_URL": f"sqlite:///{DATABASE.as_posix()}", "HOST": "127.0.0.1",
                "PORT": str(PORT), "ENABLE_INTERNAL_WB_CAPTURE": "false", "BACKUP_ENABLED": "false", "WB_TOKEN_ZHELEZOGLO": "", "WB_TOKEN_DARASHINA": ""})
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
            path = ROOT / f"_account_state_smoke.db{suffix}"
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
