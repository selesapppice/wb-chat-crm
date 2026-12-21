"""Interrupted checks in the source panel. All records and responses are artificial."""
from pathlib import Path

import pytest


def test_chat_gaps_moscow_history_and_account_isolation():
    pw = pytest.importorskip("playwright.sync_api")
    static = Path(__file__).resolve().parents[1] / "app" / "static"
    gap = dict(started_at="2026-12-06T21:02:05Z", ended_at="2026-12-06T21:04:05Z",
               duration_seconds=120, failed_attempts=2, partial_attempts=1, unfinished_attempts=3,
               recovered_events=0, reason="Ошибка <img src=invalid>")
    current = dict(gap, started_at="2026-12-06T22:01:00Z", ended_at=None, duration_seconds=95,
                   failed_attempts=0, partial_attempts=0, unfinished_attempts=0,
                   recovered_events=None, reason="Попыток в журнале нет.")
    other = dict(gap, started_at="2026-12-06T19:13:57Z", duration_seconds=6608, recovered_events=17)

    def account(key, gaps):
        checks = dict(success_count=15, interval_count=14, last_success_at=current["started_at"],
                      current_gap_seconds=95, median_interval_seconds=30, max_interval_seconds=90,
                      gap_threshold_seconds=60, gap_count=len(gaps), recent_gaps=gaps,
                      last_gap=gaps[0] if gaps else None)
        return dict(id=key, name=key, sources=[dict(id="chat_snapshot", label="Чаты", status="success",
                                                   status_label="Получено", checks=checks)])

    data = {"accounts": [account("a", [current, gap, other]), account("b", [gap, other])]}
    with pw.sync_playwright() as driver:
        browser = driver.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 920, "height": 820}, timezone_id="America/Chicago",
                                    service_workers="block")
            page.set_default_timeout(4000)
            page.route("**/*", lambda route: route.abort())
            page.set_content('<div id="syncSourcePanel"></div>')
            page.add_style_tag(path=str(static / "sync_sources.css"))
            page.evaluate("""() => {
                window.fetch = async url => {
                    if (url !== '/api/source-status') throw Error("Unexpected request");
                    return {ok: true, json: async () => window.fixture};
                };
            }""")
            page.add_script_tag(path=str(static / "sync_sources.js"))

            def load(key):
                page.evaluate("x => window.fixture = x", data)
                assert page.evaluate("id => SyncSources.load(id)", key)

            load("a")
            page.locator("[data-checks] > summary").click()
            ongoing = page.locator('[data-check-gap="open"]')
            closed = page.locator('[data-check-gap="closed"]')
            assert "07.12.2026, 01:01:00 — сейчас" in ongoing.inner_text()
            assert ongoing.locator("[data-recovered-events]").count() == 0
            assert "МСК" in page.locator(".check-gaps").inner_text()
            assert not closed.first.is_visible()
            page.locator("[data-earlier-gaps] > summary").click()
            assert "07.12.2026, 00:02:05" in closed.first.inner_text()
            assert page.locator(".check-gaps img").count() == 0
            assert gap["reason"] in closed.first.inner_text()
            assert "С ошибкой — 2" in closed.first.inner_text()
            assert "Частичных — 1" in closed.first.inner_text()
            assert "Без отметки о завершении — 3" in closed.first.inner_text()
            assert closed.first.locator("[data-recovered-events]").inner_text().endswith("— 0")
            assert closed.last.locator("[data-recovered-events]").inner_text().endswith("— 17")
            load("a")
            assert closed.first.is_visible()
            load("b")
            assert not closed.first.is_visible()
            page.locator("[data-checks] > summary").click()
            assert closed.first.is_visible() and not closed.last.is_visible()
            load("a")
            assert closed.last.is_visible()
            for width in (920, 380):
                page.set_viewport_size({"width": width, "height": 820})
                assert page.locator(".check-gaps").evaluate("el => el.scrollWidth <= el.clientWidth")
            data["accounts"] = [account("a", [])]
            load("a")
            assert page.locator(".check-gaps, .chat-checks .source-notice").count() == 0
            data["accounts"] = [account("a", [gap])]
            del data["accounts"][0]["sources"][0]["checks"]["recent_gaps"]
            load("a")
            assert "Последний перерыв" in page.locator(".chat-checks .source-notice").inner_text()
        finally:
            browser.close()
