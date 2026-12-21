"""Local browser check: two CRM users keep separate chat and workspace drafts."""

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
DATABASE = ROOT / "_user_state_smoke.db"
PORT = 8817


async def sign_in(page, login: str, password: str):
    await page.goto(f"http://127.0.0.1:{PORT}/login")
    await page.locator("#login").fill(login)
    await page.locator("#password").fill(password)
    await page.locator("#authForm button").click()
    await page.locator("#chatList").wait_for()


async def sign_out(page):
    result = await page.evaluate("async () => (await fetch('/api/auth/logout', {method: 'POST'})).ok")
    assert result


async def check():
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1440, "height": 900})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.goto(f"http://127.0.0.1:{PORT}/")
        assert await page.locator("html").get_attribute("data-crm-user-scope") == "pre-setup"
        await page.evaluate("""() => {
            window.localStorage.setItem('wbcrm.draft.zhelezoglo.1', 'legacy text');
            window.localStorage.setItem('wbcrm.scope.pre-setup.wbcrm.draft.zhelezoglo.1', 'pre-setup text');
        }""")
        await page.goto(f"http://127.0.0.1:{PORT}/login")
        await page.locator("#displayName").fill("Руководитель")
        await page.locator("#login").fill("boss")
        await page.locator("#password").fill("manager-long-password")
        await page.locator("#confirm").fill("manager-long-password")
        await page.locator("#authForm button").click()
        await page.locator("#chatList").wait_for()
        assert await page.locator("html").get_attribute("data-crm-user-scope") == "user-1"
        created = await page.evaluate("""async () => {
            const r = await fetch('/api/auth/users', {method:'POST', headers:{'Content-Type':'application/json'},
              body:JSON.stringify({login:'worker',display_name:'Сотрудник',password:'employee-long-password',role:'employee'})});
            return {status:r.status, body:await r.json()};
        }""")
        assert created["status"] == 201 and created["body"]["id"] == 2

        await page.goto(f"http://127.0.0.1:{PORT}/?account_id=zhelezoglo&chat_id=1")
        await page.locator("#conversationContent").wait_for(state="visible")
        assert await page.locator("#messageInput").input_value() == ""
        await page.locator("#messageInput").fill("Черновик руководителя")
        await page.goto(f"http://127.0.0.1:{PORT}/workspace?section=reviews&account_id=zhelezoglo")
        await page.locator("#workspaceSearch").fill("Поиск руководителя")
        await page.wait_for_timeout(350)
        await sign_out(page)

        await sign_in(page, "worker", "employee-long-password")
        assert await page.locator("html").get_attribute("data-crm-user-scope") == "user-2"
        await page.goto(f"http://127.0.0.1:{PORT}/?account_id=zhelezoglo&chat_id=1")
        await page.locator("#conversationContent").wait_for(state="visible")
        assert await page.locator("#messageInput").input_value() == ""
        await page.locator("#messageInput").fill("Черновик сотрудника")
        await page.goto(f"http://127.0.0.1:{PORT}/workspace?section=reviews&account_id=zhelezoglo")
        assert await page.locator("#workspaceSearch").input_value() == ""
        await page.locator("#workspaceSearch").fill("Поиск сотрудника")
        await page.wait_for_timeout(350)
        await sign_out(page)

        await sign_in(page, "boss", "manager-long-password")
        await page.goto(f"http://127.0.0.1:{PORT}/?account_id=zhelezoglo&chat_id=1")
        await page.locator("#conversationContent").wait_for(state="visible")
        assert await page.locator("#messageInput").input_value() == "Черновик руководителя"
        await page.goto(f"http://127.0.0.1:{PORT}/workspace?section=reviews&account_id=zhelezoglo")
        assert await page.locator("#workspaceSearch").input_value() == "Поиск руководителя"
        assert not errors, errors
        await browser.close()
    print("user_state_ui_smoke=ok")


def main():
    for suffix in ("", "-wal", "-shm", ".crm.lock"):
        (ROOT / f"_user_state_smoke.db{suffix}").unlink(missing_ok=True)
    engine = create_engine(f"sqlite:///{DATABASE.as_posix()}")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([
            Account(id="zhelezoglo", name="Тестовый", token_env="WB_TOKEN_ZHELEZOGLO", enabled=True),
            Account(id="darashina", name="Демо", token_env="WB_TOKEN_DARASHINA", enabled=True),
            Chat(id=1, account_id="zhelezoglo", wb_chat_id="test-z1", buyer_name="Тест", is_demo=False),
        ])
        db.commit()
    engine.dispose()
    env = os.environ.copy()
    env.update({"APP_MODE": "live", "DATABASE_URL": f"sqlite:///{DATABASE.as_posix()}",
                "HOST": "127.0.0.1", "PORT": str(PORT), "ALLOW_SEND_MESSAGES": "true",
                "ENABLE_INTERNAL_WB_CAPTURE": "false", "BACKUP_ENABLED": "false", "WB_TOKEN_ZHELEZOGLO": "", "WB_TOKEN_DARASHINA": ""})
    creation_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    process = subprocess.Popen([sys.executable, "-m", "app.main"], cwd=ROOT, env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=creation_flags)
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
            path = ROOT / f"_user_state_smoke.db{suffix}"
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
