"""Analytics tab «Общий пульт»: read-only report from the colleague's pult over a restricted SSH key."""
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import main, pult_analytics
from app.database import Base
from app.models import User
from app.pult_access import UserPultGrant
from app.user_auth import AUTH_COOKIE, issue_session

REPORT = {
    "filters": {"date_from": "2026-12-01", "date_to": "2026-12-07", "group": "day", "period": "custom", "articles": "main"},
    "metrics": {"reviews": 12, "average": 4.25, "negative_percent": 25.0, "approval_percent": None, "star_5": 7, "label": "x"},
    "current": {"unanswered": 3, "waiting_chats": 2},
    "unique_dialogs": {"value": 40, "exact_for_selected": False, "available_from": "2026-12-04", "available_to": "2026-12-07"},
    "cabinets": [{"id": 3, "code": "ekom", "name": "ЭКОМ", "metrics": {"reviews": 12}, "current": {"unanswered": 3}, "url": "/x"}],
    "cabinet_catalog": [{"id": 3, "code": "ekom", "name": "ЭКОМ", "enabled": True}],
    "billing_all_cabinets": {"sum": 100500},
    "dynamics": [{"date": "2026-12-01", "metrics": {"reviews": 5}, "stocks": {"a": 1}}],
    "complete": True, "warnings": ["Примечание"], "status": {"captured_at": "2026-12-07T10:00:00"},
    "generated_at": "2026-12-07T10:01:00",
}


def settings(tmp_path, **extra):
    key, hosts = tmp_path / "key", tmp_path / "hosts"
    key.write_text("k")
    hosts.write_text("h")
    values = dict(pult_analytics_host="pult.example", pult_analytics_user="user3", pult_analytics_key=str(key),
                  pult_analytics_known_hosts=str(hosts), pult_analytics_timeout_seconds=30, pult_analytics_cache_seconds=300)
    values.update(extra)
    return SimpleNamespace(**values)


@pytest.fixture(autouse=True)
def clear_cache():
    pult_analytics._cache.clear()
    yield
    pult_analytics._cache.clear()


def test_trim_keeps_report_fields_and_drops_billing():
    data = pult_analytics.trim(REPORT)
    assert "billing_all_cabinets" not in data and "stocks" not in data["dynamics"][0]
    assert data["metrics"] == {"reviews": 12, "average": 4.25, "negative_percent": 25.0, "approval_percent": None, "star_5": 7}
    assert data["cabinets"] == [{"code": "ekom", "name": "ЭКОМ", "metrics": {"reviews": 12}, "current": {"unanswered": 3}}]
    assert data["catalog"] == [{"code": "ekom", "name": "ЭКОМ"}]
    assert data["unique_dialogs"]["value"] == 40 and data["captured_at"] == "2026-12-07T10:00:00"


def test_fetch_caches_until_ttl(tmp_path):
    calls, clock = [], [100.0]
    runner = lambda s, p: calls.append(p) or REPORT  # noqa: E731
    conf = settings(tmp_path)
    params = {"period": "7", "group": "day", "cabinet_ids": "all"}
    assert pult_analytics.fetch(params, conf, runner, lambda: clock[0])["cached"] is False
    clock[0] += 299
    assert pult_analytics.fetch(params, conf, runner, lambda: clock[0])["cached"] is True
    clock[0] += 2
    assert pult_analytics.fetch(params, conf, runner, lambda: clock[0])["cached"] is False
    assert len(calls) == 2


def test_ssh_command_is_fixed_and_strict(tmp_path, monkeypatch):
    monkeypatch.setattr(pult_analytics.shutil, "which", lambda name: "ssh")
    conf = settings(tmp_path)
    cmd = pult_analytics._command(conf, {"period": "7", "group": "day", "cabinet_ids": "all"})
    assert cmd[-2:] == ["user3@pult.example", "cabinet_ids=all group=day period=7"]
    assert "StrictHostKeyChecking=yes" in cmd and "BatchMode=yes" in cmd and "IdentitiesOnly=yes" in cmd


@pytest.mark.parametrize("stdout, message", [
    (b"", "недоступен"),
    (b'{"error": "bad period"}', "недоступен"),
    (b"[1]", "Неожиданный"),
])
def test_run_maps_failures(tmp_path, monkeypatch, stdout, message):
    monkeypatch.setattr(pult_analytics.shutil, "which", lambda name: "ssh")
    monkeypatch.setattr(pult_analytics.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 255, stdout=stdout, stderr=b"denied"))
    with pytest.raises(pult_analytics.PultUnavailable, match=message):
        pult_analytics._run(settings(tmp_path), {"period": "7"})


@pytest.fixture
def client(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'pult.sqlite3'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(main, "auth_session_factory", sessions)
    conf = settings(tmp_path)
    seen = []
    monkeypatch.setattr(pult_analytics, "get_settings", lambda: conf)
    def report(s, p):
        seen.append(p)
        return {**REPORT, "filters": {**REPORT["filters"], **p}}
    monkeypatch.setattr(pult_analytics, "_run", report)
    http = TestClient(main.app, base_url="http://127.0.0.1:8137")
    with sessions.begin() as db:
        user = User(login="staff", display_name="Сотрудник", role="employee", active=True, password_salt="-", password_hash="-")
        db.add(user)
        db.flush()
        db.add(UserPultGrant(user_id=user.id, capability="analytics.view"))
        token = issue_session(db, user)
    assert http.get("/api/analytics/pult").status_code == 401
    http.cookies.set(AUTH_COOKIE, token)
    http.seen, http.conf = seen, conf
    yield http
    http.close()
    engine.dispose()


def test_endpoint_validates_and_maps_period(client):
    ok = client.get("/api/analytics/pult", params={"date_from": "2026-12-01", "date_to": "2026-12-07", "group": "week"})
    assert ok.status_code == 200 and ok.json()["configured"] is True and ok.json()["metrics"]["reviews"] == 12
    assert client.seen[-1] == {"date_from": "2026-12-01", "date_to": "2026-12-07", "group": "week", "cabinet_ids": "all"}
    client.get("/api/analytics/pult", params={"period": "all", "cabinet_ids": "ekom,verkeev"})
    assert client.seen[-1] == {"period": "all", "group": "day", "cabinet_ids": "ekom,verkeev"}
    assert client.get("/api/analytics/pult", params={"cabinet_ids": "ekom;rm -rf"}).status_code == 422
    assert client.get("/api/analytics/pult", params={"period": "x"}).status_code == 422
    assert client.get("/api/analytics/pult", params={"date_from": "2026-12-01"}).status_code == 422
    assert client.get("/api/analytics/pult", params={"date_from": "2026-12-08", "date_to": "2026-12-01"}).status_code == 422


def test_endpoint_refresh_and_unavailable(client, monkeypatch):
    client.get("/api/analytics/pult")
    assert client.get("/api/analytics/pult").json()["cached"] is True
    assert client.get("/api/analytics/pult", params={"refresh": "true"}).json()["cached"] is False
    pult_analytics._cache.clear()

    def down(s, p):
        raise pult_analytics.PultUnavailable("Сервер пульта не ответил вовремя.")
    monkeypatch.setattr(pult_analytics, "_run", down)
    failed = client.get("/api/analytics/pult")
    assert failed.status_code == 503 and "не ответил" in failed.json()["detail"]


def test_endpoint_reports_not_configured(client):
    Path(client.conf.pult_analytics_key).unlink()
    payload = client.get("/api/analytics/pult").json()
    assert payload["configured"] is False
    assert not any(payload["capabilities"][key] for key in ("summary", "details", "excel"))
    assert client.seen == []


def test_pult_tab_renders_report_safely():
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright
    root = Path(__file__).resolve().parents[1]
    script = (root / "app/static/analytics-pult.js").read_text(encoding="utf8")
    payload = {"configured": True, **pult_analytics.trim(REPORT), "cached": False}
    payload["cabinets"][0]["name"] = "ЭКОМ <b>x</b>"
    payload["warnings"] = ["<img src=x onerror=alert(1)>"]
    requested = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        try:
            page = browser.new_page(viewport={"width": 390, "height": 850}, service_workers="block")
            page.route("**/*", lambda route: route.abort())
            page.set_content('<meta charset="utf-8"><main id="panel"></main>')
            for name in ("app.css", "analytics-workspace.css", "analytics-overview.css"):
                page.add_style_tag(content=(root / "app/static" / name).read_text(encoding="utf8"))
            page.expose_function("record", lambda url: requested.append(url))
            page.add_script_tag(content="""
                window.PAYLOAD = null;
                function readJson(key, fallback) { try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; } }
                window.fetch = async url => {
                    await window.record(url);
                    const payload = url.endsWith('/status') ? {configured:window.PAYLOAD.configured,permissions:{view:true,export:false},capabilities:{summary:true}} : window.PAYLOAD;
                    return new Response(JSON.stringify(payload),{headers:{'Content-Type':'application/json'}});
                };
                window.WbAnalyticsWorkspace = {error: (c, e) => { c.textContent = 'ERR ' + e.message; }};
            """ + script)
            page.evaluate("p => { window.PAYLOAD = p; }", payload)
            ctx = "{period:'custom', dateFrom:'2026-12-01', dateTo:'2026-12-07', isCurrent:()=>true}"
            page.evaluate(f"() => WbPultAnalytics.display(document.querySelector('#panel'), {ctx})")
            host = page.locator("#panel")
            expect(host).to_contain_text("Отзывы и вопросы")
            expect(host).to_contain_text("4,25 ★")
            expect(host).to_contain_text("ЭКОМ <b>x</b>")
            dialogs = host.locator(".pult-summary dl > div").filter(has_text="Уникальные диалоги")
            expect(dialogs.locator("dd")).to_have_text("40\n04.12.2026 – 07.12.2026", use_inner_text=True)
            period = dialogs.locator("small")
            expect(period).to_be_visible()
            expect(period).to_have_attribute("title", "Точный период для уникальных диалогов: 04.12.2026 – 07.12.2026")
            expect(host.locator("b")).to_have_count(0)
            expect(host.locator("img")).to_have_count(0)
            assert "date_from=2026-12-01" in requested[-1] and "date_to=2026-12-07" in requested[-1]
            page.evaluate("window.PAYLOAD.unique_dialogs.exact_for_selected = true")
            page.evaluate(f"() => WbPultAnalytics.display(document.querySelector('#panel'), {ctx})")
            expect(dialogs.locator("dd")).to_have_text("40")
            expect(period).to_have_count(0)
            page.evaluate("() => { window.PAYLOAD = {configured: false}; }")
            page.evaluate(f"() => WbPultAnalytics.display(document.querySelector('#panel'), {ctx})")
            expect(host).to_contain_text("Общий пульт не подключён")
        finally:
            browser.close()
