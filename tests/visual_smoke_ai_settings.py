"""Local-only UI check of saved AI switches. No provider or WB action is used."""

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
from app.models import Account


ROOT = Path(__file__).resolve().parent.parent
DATABASE = ROOT / "_ai_settings_smoke.db"
PORT = 8818


async def check():
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1440, "height": 900})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.goto(f"http://127.0.0.1:{PORT}/login")
        await page.locator("#displayName").fill("Руководитель")
        await page.locator("#login").fill("boss")
        await page.locator("#password").fill("manager-long-password")
        await page.locator("#confirm").fill("manager-long-password")
        await page.locator("#authForm button").click()
        await page.locator("#settingsButton").wait_for()
        created = await page.evaluate("""async () => {
            const r = await fetch('/api/auth/users', {method:'POST', headers:{'Content-Type':'application/json'},
              body:JSON.stringify({login:'worker',display_name:'Сотрудник',password:'employee-long-password',role:'employee'})});
            return r.status;
        }""")
        assert created == 201
        await page.locator("#settingsButton").click()
        await page.locator('[data-settings-tab="ai"]').click()
        await page.locator(".ai-connection").wait_for()
        assert "не подключён" in await page.locator(".ai-connection").inner_text()
        await page.locator('[data-ai-toggle][data-scope="global"][data-agent="all"]').check()
        await page.locator('[data-ai-toggle][data-scope="global"][data-agent="complaints"]').check()
        await page.locator("#aiAccountSelect").select_option("zhelezoglo")
        await page.locator('[data-ai-toggle][data-scope="account"][data-agent="all"]').check()
        await page.locator('[data-ai-toggle][data-scope="account"][data-agent="complaints"]').check()
        await page.get_by_text("Разрешено в настройках · нет подключения").wait_for()
        await page.screenshot(path=str(ROOT / "local_ai_settings_smoke.png"))
        assert await page.evaluate("async () => (await fetch('/api/auth/logout', {method:'POST'})).ok")
        await page.goto(f"http://127.0.0.1:{PORT}/login")
        await page.locator("#login").fill("worker")
        await page.locator("#password").fill("employee-long-password")
        await page.locator("#authForm button").click()
        await page.locator("#settingsButton").wait_for()
        await page.locator("#settingsButton").click()
        await page.locator('[data-settings-tab="ai"]').click()
        await page.locator(".ai-connection").wait_for()
        await page.locator('[data-ai-toggle][data-scope="global"][data-agent="all"]').uncheck()
        await page.get_by_text("Общая пауза для всех кабинетов", exact=True).first.wait_for()
        await page.locator(".ai-history summary").click()
        assert "Сотрудник" in await page.locator(".ai-history").inner_text()
        assert not errors, errors
        await browser.close()
    print("ai_settings_ui_smoke=ok")


def main():
    for suffix in ("", "-wal", "-shm"):
        (ROOT / f"_ai_settings_smoke.db{suffix}").unlink(missing_ok=True)
    engine = create_engine(f"sqlite:///{DATABASE.as_posix()}")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([
            Account(id="zhelezoglo", name="Тестовый", token_env="WB_TOKEN_ZHELEZOGLO", enabled=True),
            Account(id="darashina", name="Демо", token_env="WB_TOKEN_DARASHINA", enabled=True),
        ])
        db.commit()
    engine.dispose()
    env = os.environ.copy()
    env.update({"APP_MODE": "live", "DATABASE_URL": f"sqlite:///{DATABASE.as_posix()}",
                "HOST": "127.0.0.1", "PORT": str(PORT), "BACKUP_ENABLED": "false",
                "ENABLE_INTERNAL_WB_CAPTURE": "false", "WB_TOKEN_ZHELEZOGLO": "", "WB_TOKEN_DARASHINA": ""})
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
        for suffix in ("", "-wal", "-shm"):
            path = ROOT / f"_ai_settings_smoke.db{suffix}"
            for attempt in range(10):
                try:
                    path.unlink(missing_ok=True)
                    break
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.25)
        (ROOT / "_ai_settings_smoke.db.crm.lock").unlink(missing_ok=True)


if __name__ == "__main__":
    main()
