"""Report history over several pages. Only synthetic rows in temporary SQLite."""
from datetime import timedelta
import json
import os
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import reporting
from app.config import Settings
from app.database import Base
from app.models import Account, Chat, ManagerReport, ManagerReportRevision, User, utcnow
from app.user_auth import Principal


PILOT = "zhelezoglo"


def test_history_pages_keep_time_and_id_order_under_inserts(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'history.db'}"
    cfg = Settings(_env_file=None, active_accounts=PILOT, database_url=url, backup_enabled=False)
    monkeypatch.setattr(reporting, "get_settings", lambda: cfg)
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    now = utcnow()
    with sessions.begin() as db:
        db.add(Account(id=PILOT, name="Тест", token_env="TEST"))
        db.add(User(id=1, login="test", display_name="Тест", role="manager",
                    password_salt="unused", password_hash="unused"))
        for rid in (1, 2):
            db.add(Chat(id=rid, account_id=PILOT, wb_chat_id=f"chat-{rid}"))
            db.add(ManagerReport(id=rid, account_id=PILOT, chat_id=rid, author_user_id=1))
        for i in range(1, 324):
            db.add(ManagerReportRevision(
                id=i, account_id=PILOT, report_id=1, event="report_edited",
                created_at=now - timedelta(seconds=i % 3), actor_name="Тест",
                changes_json=json.dumps({"comment": {"before": "a", "after": str(i)},
                                         "return_phone": {"before": "private", "after": "private"},
                                         "masked": {"value_hidden": True, "after": "private"}})))
        db.add(ManagerReportRevision(id=324, account_id=PILOT, report_id=2,
                                     event="report_created", created_at=now))

    def database():
        with sessions() as db:
            yield db

    app = FastAPI()
    app.include_router(reporting.router)
    app.dependency_overrides[reporting.get_report_db] = database
    principal = None

    @app.middleware("http")
    async def synthetic_identity(request, call_next):
        request.state.auth_user = principal
        return await call_next(request)

    path = f"/api/reports/1/history?account_id={PILOT}"
    with TestClient(app) as client:
        assert client.get(path).status_code == 401
        principal = Principal(1, "test", "Тест", "manager")
        first = client.get(path).json()
        assert len(first["history"]) == 300 and first["has_more"]
        assert "private" not in str(first)
        assert first["history"][0]["changes"]["return_phone"]["value_hidden"]
        assert client.get(path + "&cursor=324").status_code == 422
        for bad in ("limit=0", "limit=301", "cursor=0", "cursor=abc", "cursor=99999999999999999999"):
            assert client.get(path + "&" + bad).status_code == 422
        with sessions.begin() as db:
            db.add(ManagerReportRevision(id=325, account_id=PILOT, report_id=1, event="report_edited",
                                         created_at=now + timedelta(seconds=5)))
        more = path + "&cursor=" + str(first["next_cursor"]) + "&limit=11"
        principal = None
        assert client.get(more).status_code == 401
        principal = Principal(2, "reader", "Читатель", "employee")
        assert client.get(more).status_code == 404
        principal = Principal(2, "reader", "Читатель", "employee", permissions=frozenset({"reports", "reports.all"}))
        ids = [r["id"] for r in first["history"]]
        data = first
        while data["has_more"]:
            data = client.get(path + "&cursor=" + str(data["next_cursor"]) + "&limit=11").json()
            assert 0 < len(data["history"]) <= 11 and "private" not in str(data)
            ids.extend(r["id"] for r in data["history"])
            assert len(ids) <= 323
        assert data["next_cursor"] is None
        assert ids == sorted(range(1, 324), key=lambda i: (i % 3, -i))
        assert client.get(path + "&limit=1").json()["history"][0]["id"] == 325
    engine.dispose()


def test_history_browser_expands_all_and_ignores_stale_pages():
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright, expect
    src = (Path(__file__).resolve().parents[1] / "app/static/app.js").read_text(encoding="utf-8")
    code = src[src.index("const reportHistoryEventNames"):src.index("function safeImageUrl")]
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        page = browser.new_page()
        page.route("**/*", lambda route: route.abort())
        page.set_content('<details open id="reportHistory"><summary>История</summary><div id="reportHistoryList"></div></details>')
        page.add_script_tag(content="""
            const $ = sel => document.querySelector(sel);
            const escapeHtml = value => String(value).replaceAll("<", "&lt;").replaceAll(">", "&gt;");
            const formatTime = () => "12:00";
            let activeReport = {id: 1, account_id: "zhelezoglo"}, reportWindowRevision = 1, reportHistoryRequest = 0;
            const isOpenReport = (r, v) => r.id === activeReport.id && v === reportWindowRevision;
            const fields = Object.fromEntries(Array.from({length: 8}, (_, i) => ["field" + i, {after: "ok"}]));
            fields.comment = {after: "a".repeat(190) + " Конец <b>текста</b>"};
            fields.return_phone = {after: "private"};
            let attempt = 0, done;
            async function api(url) {
              if (!url.includes("cursor=")) return {history: [{id: 90, event: "report_edited", changes: fields}], has_more: true, next_cursor: 90};
              if (++attempt === 1) throw new Error("Проверка повтора");
              if (attempt === 2) return {history: [{id: 89, event: "report_created", changes: {}}], has_more: true, next_cursor: 89};
              return new Promise(resolve => { done = resolve; });
            }
        """ + code)
        page.evaluate("loadReportHistory()")
        page.get_by_text("Остальные изменения", exact=False).click()
        page.get_by_text("Комментарий · показать полностью").click()
        history = page.locator("#reportHistoryList")
        expect(history).to_contain_text("Конец <b>текста</b>")
        expect(history.locator("b")).to_have_count(0)
        expect(history).not_to_contain_text("private")
        history.get_by_role("button").click()
        expect(history).to_contain_text("Проверка повтора")
        history.get_by_role("button", name="Повторить").click()
        expect(history.locator("article")).to_have_count(2)
        history.get_by_role("button").click()
        page.evaluate("""async () => {
            reportWindowRevision++;
            activeReport = {id: 2, account_id: "zhelezoglo"};
            await loadReportHistory();
            done({history:[{id: 2, event:"stale"}]});
        }""")
        expect(history.locator("article")).to_have_count(1)
        expect(history).not_to_contain_text("stale")
        browser.close()
