"""Local-only CHAT-02 browser check: combined filters, account state, draft update."""

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

from playwright.async_api import async_playwright
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, Chat, ChatNote, ManagerReport


ROOT = Path(__file__).resolve().parent.parent
PORT = 8828
BASE = f"http://127.0.0.1:{PORT}"


async def check():
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1440, "height": 940})
        errors = []
        queries = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("request", lambda request: queries.append(request.url) if "/api/chats?" in request.url else None)
        try:
            await page.goto(f"{BASE}/login")
            await page.locator("#displayName").fill("Руководитель")
            await page.locator("#login").fill("boss")
            await page.locator("#password").fill("manager-long-password")
            await page.locator("#confirm").fill("manager-long-password")
            await page.locator("#authForm button").click()
            await page.locator("#settingsButton").wait_for()

            await page.goto(f"{BASE}/?account_id=zhelezoglo")
            await page.locator("#missingReportQuick").wait_for(state="visible")
            await page.locator("#missingReportQuick").click()
            assert await page.locator("#missingReportQuick").get_attribute("aria-pressed") == "true"
            await page.locator("#chatFilterPanel > summary").click()
            form = page.locator("#chatFilterForm")
            await form.locator('[name="note_filter"]').select_option("present")
            await form.locator('[name="article"]').fill("111")
            await page.screenshot(path=str(ROOT / "local_chat_filters_panel_smoke.png"))
            await form.locator('button[type="submit"]').click()
            await page.locator('.chat-card:has-text("Первый")').wait_for()
            assert await page.locator(".chat-card").count() == 1
            assert any("report_filter=missing" in url and "note_filter=present" in url and "article=111" in url for url in queries)
            await page.locator('.filters [data-filter="unread"]').click()
            await page.locator('.chat-card:has-text("Первый")').wait_for()
            assert await page.locator(".chat-card").count() == 1
            assert any("read_filter=unread" in url and "report_filter=missing" in url for url in queries)
            await page.screenshot(path=str(ROOT / "local_chat_filters_smoke.png"))

            await page.locator('[data-account-tab="darashina"]').click()
            assert await page.locator("#missingReportQuick").get_attribute("aria-pressed") == "false"
            await page.locator('[data-account-tab="zhelezoglo"]').click()
            assert await page.locator("#missingReportQuick").get_attribute("aria-pressed") == "true"
            await page.locator("#chatFilterPanel > summary").click()
            assert await form.locator('[name="note_filter"]').input_value() == "present"
            assert await form.locator('[name="article"]').input_value() == "111"
            await page.locator("#chatFilterPanel > summary").click()
            await page.locator('.chat-card:has-text("Первый")').click()
            await page.locator("#templateButtons [data-template-id]").first.click()
            composer = page.locator("#messageInput")
            assert await composer.input_value() == "Здравствуйте! Сейчас всё проверим."
            await composer.fill("Здравствуйте! Проверяем ваш вопрос.")
            assert await composer.input_value() == "Здравствуйте! Проверяем ваш вопрос."
            await page.get_by_role("button", name="Создать отчёт", exact=True).click()
            await page.locator("#reportForm").wait_for(state="visible")
            await page.locator('#reportModal [data-close="reportModal"]').click()
            await page.locator(".chat-card").wait_for(state="detached")
            assert "По выбранным условиям диалогов нет" in await page.locator("#chatList").inner_text()
            await page.locator("#chatFilterPanel > summary").click()
            await form.locator('[name="report_filter"]').select_option("complete")
            await form.locator('[name="note_filter"]').select_option("absent")
            await form.locator('[name="article"]').fill("222")
            await form.locator('[name="category"]').fill("Техника")
            await form.locator('[name="date_from"]').fill("2026-12-01")
            await form.locator('[name="date_to"]').fill("2026-12-05")
            await form.locator('[name="review_filter"]').select_option("present")
            await form.locator('[name="review_rating"]').select_option("2")
            await form.locator('[name="review_status"]').select_option("visible")
            await form.locator('[name="return_filter"]').select_option("present")
            await form.locator('[name="return_status"]').fill("status:2")
            await form.locator('button[type="submit"]').click()
            await page.wait_for_function("document.querySelector('#chatFilterPanel').open === false")
            await page.locator("#chatList:not(.is-loading)").wait_for()
            params = parse_qs(urlsplit(queries[-1]).query)
            for key, value in {
                "report_filter": "complete", "note_filter": "absent", "article": "222",
                "category": "Техника", "date_from": "2026-12-01", "date_to": "2026-12-05",
                "review_filter": "present", "review_rating": "2", "review_status": "visible",
                "return_filter": "present", "return_status": "status:2", "read_filter": "unread",
            }.items():
                assert params.get(key) == [value], (key, params)
            await page.reload()
            await page.locator("#chatFilterPanel > summary").click()
            assert await page.locator('#chatFilterForm [name="report_filter"]').input_value() == "complete"
            assert await page.locator('#chatFilterForm [name="return_status"]').input_value() == "status:2"
            await page.locator("#resetChatFilters").click()
            assert await page.locator("#missingReportQuick").get_attribute("aria-pressed") == "false"
            await page.set_viewport_size({"width": 750, "height": 780})
            await page.locator("#chatFilterPanel > summary").click()
            panel_box = await page.locator("#chatFilterForm").bounding_box()
            assert panel_box and panel_box["x"] >= 0 and panel_box["x"] + panel_box["width"] <= 750
            assert panel_box["y"] + panel_box["height"] <= 780
            assert not errors, errors
            print("chat_filters_browser_smoke=ok")
        finally:
            await browser.close()


def main():
    temporary = tempfile.mkdtemp(prefix="wbcrm_chat_filters_")
    try:
        database = Path(temporary) / "chat_filters.db"
        engine = create_engine(f"sqlite:///{database.as_posix()}")
        Base.metadata.create_all(engine)
        now = datetime.now(timezone.utc)
        with Session(engine) as db:
            db.add_all([
                Account(id="zhelezoglo", name="Тестовый", token_env="WB_TOKEN_ZHELEZOGLO", enabled=True),
                Account(id="darashina", name="Демо", token_env="WB_TOKEN_DARASHINA", enabled=True),
            ])
            db.flush()
            db.add_all([
                Chat(id=1001, account_id="zhelezoglo", wb_chat_id="z-1001", buyer_name="Первый", article="111", unread=2, updated_at=now),
                Chat(id=1002, account_id="zhelezoglo", wb_chat_id="z-1002", buyer_name="Второй", article="222", unread=0, updated_at=now - timedelta(days=1)),
                Chat(id=2001, account_id="darashina", wb_chat_id="d-2001", buyer_name="Третий", article="111", unread=1, updated_at=now),
            ])
            db.flush()
            db.add(ChatNote(account_id="zhelezoglo", chat_id=1001, text="Важное обращение"))
            db.add(ManagerReport(account_id="zhelezoglo", chat_id=1002, status="draft"))
            db.commit()
        engine.dispose()
        env = os.environ.copy()
        env.update({"APP_MODE": "demo", "DATABASE_URL": f"sqlite:///{database.as_posix()}",
                    "HOST": "127.0.0.1", "PORT": str(PORT), "BACKUP_ENABLED": "false",
                    "ENABLE_INTERNAL_WB_CAPTURE": "false", "WB_TOKEN_ZHELEZOGLO": "",
                    "WB_TOKEN_DARASHINA": "", "WB_TOKEN_POBEDA": ""})
        log_path = Path(temporary) / "server.log"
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
                asyncio.run(check())
            finally:
                process.terminate()
                process.wait(timeout=10)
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
