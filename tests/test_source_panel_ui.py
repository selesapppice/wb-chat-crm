"""Render the source panel in a browser with intercepted local responses only."""

from datetime import datetime, timezone
import os
from pathlib import Path

import pytest


def test_source_panel_is_readable_and_never_retries_passive_f12():
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    now = datetime.now(timezone.utc).isoformat()
    source = lambda source_id, status, can_retry: {
        "id": source_id,
        "label": {"feedbacks": "Отзывы", "returns": "Возвраты WB", "adspower_f12": "AdsPower / F12"}[source_id],
        "status": status,
        "status_label": {"error": "Ошибка", "success": "Получено", "passive": "Пассивное наблюдение"}[status],
        "last_attempt_at": now,
        "last_success_at": now if status == "success" else None,
        "last_data_at": now if source_id == "adspower_f12" else None,
        "age_seconds": 3600 if status == "success" else None,
        "result_label": "Последний ответ: 4 записи" if status == "success" else None,
        "last_error": "WB API временно недоступен" if status == "error" else None,
        "retry_reason": None if can_retry else "Этот источник нельзя повторять сейчас.",
        "retry_at": None,
        "can_retry": can_retry,
    }
    payload = {"accounts": [{
        "id": "zhelezoglo", "name": "Железогло", "token_configured": True,
        "sid_confirmed": True, "sources": [
            source("feedbacks", "error", True),
            source("returns", "success", False),
            source("adspower_f12", "passive", False),
        ],
    }]}
    payload["accounts"][0]["sources"].append({
        "id":"seller_return_archive","label":"Архив заявок Seller","status":"saved","status_label":"Сохранено",
        "manual_import":True,"scheduled":True,"last_data_at":now,"collection_success_at":now,
        "collection_attempt_at":now,"age_seconds":5,"can_retry":False,
        "result_label":"Заявок по последнему полученному списку: 47",
        "retry_reason":"Обновляется раз в сутки. Полнота всей истории WB не подтверждена."})
    retry_calls = []

    def respond(route):
        if route.request.url.endswith("/api/source-status"):
            route.fulfill(json=payload)
        elif route.request.url.endswith("/feedbacks/retry"):
            retry_calls.append(route.request.url)
            route.fulfill(json={"result": {"feedbacks": 2, "changed": False}})
        else:
            route.fulfill(body="<html><body><section class='settings-panel'><div id='syncSourcePanel'></div></section></body></html>",
                          content_type="text/html")

    static = Path(__file__).resolve().parents[1] / "app" / "static"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("CRM_TEST_CHROMIUM_PATH"))
        try:
            page = browser.new_page(viewport={"width": 980, "height": 760})
            page.route("http://127.0.0.1:9933/**", respond)
            page.goto("http://127.0.0.1:9933/")
            page.add_style_tag(path=str(static / "sync_sources.css"))
            page.add_script_tag(path=str(static / "sync_sources.js"))
            page.evaluate("window.SyncSources.load('zhelezoglo')")
            assert page.locator(".source-card").count() == 4
            assert page.locator(".source-card-head h4").all_text_contents() == ["Отзывы", "Возвраты WB", "AdsPower / F12", "Архив заявок Seller"]
            archive=page.locator(".source-card").filter(has=page.get_by_role("heading",name="Архив заявок Seller",exact=True))
            assert "47" in archive.inner_text() and archive.locator("button").count()==0
            assert "Нет подтверждённого времени" not in archive.inner_text()
            capture = page.locator("[data-source='adspower_f12']")
            assert capture.locator("button").count() == 0
            assert capture.locator(".source-status").get_attribute("data-status") == "not_received"
            assert "Последний новый ответ WB" in capture.inner_text()
            assert "Последний приём ответа WB" in capture.inner_text()
            assert page.locator("[data-source-retry='feedbacks']").is_enabled()
            page.locator("[data-source-retry='feedbacks']").click()
            page.locator(".source-notice").wait_for()
            assert "Источник проверен" in page.locator(".source-notice").inner_text()
            assert len(retry_calls) == 1
            payload["accounts"][0]["sources"].append(dict(source("returns", "success", False),
                id="finance_sales_auto", label="Отчёт о реализации WB", history_coverage={
                    "label": "Периоды по 28.02.2024 загружены", "checked_days": 31,
                    "total_days": 100, "percent": 31,
                    "note": "Прогресс по датам, а не процент всех записей WB."}))
            page.evaluate("window.SyncSources.load('zhelezoglo')")
            progress = page.get_by_role("progressbar", name="Пройдено дней истории")
            progress.wait_for(state="visible")
            assert progress.get_attribute("value") == "31"
            assert "31 из 100 дней" in page.locator(".source-history").inner_text()
            assert "28.02.2024" in page.locator(".source-history").inner_text()
            payload["accounts"].append({
                "id": "darashina", "name": "Дарашина", "token_configured": True, "sid_confirmed": True,
                "sources": [dict(source("adspower_f12", "passive", False), heartbeat_status="online",
                                 heartbeat_label="Мост на связи", last_heartbeat_at=now, last_data_at=None,
                                 last_result_count=0)],
            })
            page.evaluate("window.SyncSources.load('darashina')")
            assert page.locator("#sourceAccountSelect").input_value() == "darashina"
            assert capture.locator(".source-status").inner_text() == "Мост на связи"
            assert "Ответов пока нет" in capture.inner_text()
            changed = payload["accounts"][1]["sources"][0]
            changed.update(heartbeat_status="stale", heartbeat_label="Связь потеряна", last_ingest_at=now,
                           capture_kinds=[{"kind": "orders", "count": 2, "last_data_at": now}])
            page.evaluate("window.SyncSources.load('darashina')")
            assert capture.locator(".source-status").inner_text() == "Связь потеряна"
            capture.locator("summary").click()
            assert capture.locator("dt").inner_text() == "Лента заказов"
            page.evaluate("window.SyncSources.load('darashina')")
            assert capture.locator("details").get_attribute("open") is not None
        finally:
            browser.close()
