"""Local-only browser smoke for AN-05 controls on disposable SQLite."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen

from playwright.async_api import async_playwright
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import Account, NegativeReviewClassification, ReviewSnapshot


ROOT = Path(__file__).resolve().parent.parent
PORT = 8827
BASE = f"http://127.0.0.1:{PORT}"


async def check():
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1510, "height": 970})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        try:
            await page.goto(f"{BASE}/login")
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
            await page.goto(f"{BASE}/workspace?section=reviews&account_id=zhelezoglo")
            negative = page.locator('[data-negative-review][data-feedback-id="negative-z"]')
            await negative.wait_for()
            positive = page.locator('[data-negative-review][data-feedback-id="resolved-z"]')
            assert await positive.count() == 1, "A classified review remains visible after a rating increase"
            await negative.locator(":scope > summary").click()
            await negative.locator('[data-reason-code][value="defect"]').check()
            await negative.locator('[data-reason-code][value="missing_parts"]').check()
            await negative.locator("[data-primary-reason]").select_option("missing_parts")
            await negative.locator("[data-save-reasons]").click()
            await negative.get_by_text("Сохранено в CRM", exact=False).wait_for()
            assert "2 отмечено" in await negative.locator(":scope > summary").inner_text()
            await negative.locator(".negative-catalog summary").click()
            await negative.locator('[data-reason-create] input[name="label"]').fill("Сильный шум")
            await negative.locator('[data-reason-create] select[name="scope"]').select_option("category")
            await negative.locator('[data-reason-create] input[name="category_key"]').fill("Техника")
            await negative.locator('[data-reason-create] button[type="submit"]').click()
            await negative.get_by_text("Причина добавлена", exact=False).wait_for()
            await negative.locator(".negative-reason-option", has_text="Сильный шум").click()
            await negative.locator("[data-save-reasons]").click()
            await negative.get_by_text("Сохранено в CRM", exact=False).wait_for()
            assert "3 отмечено" in await negative.locator(":scope > summary").inner_text()
            await negative.locator(".negative-reason-history summary").click()
            assert await negative.locator(".negative-reason-history li").count() == 2
            await page.screenshot(path=str(ROOT / "local_negative_controls_smoke_reviews.png"))

            await page.locator('[data-section="analytics"]').click()
            await page.locator('[data-analytics-tab="negative"]').click()
            threshold = page.locator("[data-negative-threshold]")
            await threshold.wait_for(state="visible")
            await threshold.locator("[data-threshold-form]").first.wait_for()
            assert await threshold.locator("[data-threshold-form]").count() == 2
            zform = threshold.locator('[data-threshold-form][data-account-id="zhelezoglo"]')
            dform = threshold.locator('[data-threshold-form][data-account-id="darashina"]')
            await zform.locator("select").select_option("4")
            await zform.locator('button[type="submit"]').click()
            await zform.get_by_text("Порог сохранён", exact=False).wait_for()
            assert await dform.locator("select").input_value() == "3"
            await page.screenshot(path=str(ROOT / "local_negative_controls_smoke_analytics.png"))

            await page.evaluate("async () => (await fetch('/api/auth/logout', {method:'POST'})).ok")
            await page.goto(f"{BASE}/login")
            await page.locator("#login").fill("worker")
            await page.locator("#password").fill("employee-long-password")
            await page.locator("#authForm button").click()
            await page.locator("#settingsButton").wait_for()
            await page.goto(f"{BASE}/workspace?section=reviews&account_id=zhelezoglo")
            negative = page.locator('[data-negative-review][data-feedback-id="negative-z"]')
            await negative.locator(":scope > summary").click()
            await negative.locator('[data-reason-code][value="defect"]').wait_for()
            assert await negative.locator(".negative-catalog").count() == 0
            await page.locator('[data-section="analytics"]').click()
            await page.locator('[data-analytics-tab="negative"]').click()
            await page.locator('[data-threshold-form][data-account-id="zhelezoglo"] select').wait_for()
            assert await page.locator('[data-threshold-form][data-account-id="zhelezoglo"] select').is_disabled()
            assert not errors, errors
            print("negative_controls_browser_smoke=ok")
        finally:
            await browser.close()


def main():
    temporary = tempfile.mkdtemp(prefix="wbcrm_negative_ui_")
    try:
        database = Path(temporary) / "negative.db"
        engine = create_engine(f"sqlite:///{database.as_posix()}")
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            db.add_all([
                Account(id="zhelezoglo", name="Тестовый", token_env="WB_TOKEN_ZHELEZOGLO", enabled=True),
                Account(id="darashina", name="Демо", token_env="WB_TOKEN_DARASHINA", enabled=True),
            ])
            db.flush()
            db.add_all([
                ReviewSnapshot(account_id="zhelezoglo", feedback_id="negative-z", nm_id="123", rating=2,
                               current_text="Шумит после включения", review_created_at=datetime.now(timezone.utc),
                               raw_json=json.dumps({"productInfo": {"name": "Тестовый прибор", "category": "Техника"}})),
                ReviewSnapshot(account_id="zhelezoglo", feedback_id="resolved-z", nm_id="124", rating=5,
                               current_text="Оценка выросла", review_created_at=datetime.now(timezone.utc)),
                ReviewSnapshot(account_id="darashina", feedback_id="negative-d", nm_id="456", rating=2,
                               current_text="Тестовый отзыв второго кабинета", review_created_at=datetime.now(timezone.utc)),
            ])
            db.flush()
            db.add(NegativeReviewClassification(account_id="zhelezoglo", feedback_id="resolved-z",
                                                reason_codes_json='["defect"]', primary_reason_code="defect"))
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
