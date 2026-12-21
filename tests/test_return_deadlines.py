import json
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import main, services, workspace_modules
from app.config import Settings
from app.database import Base
from app.models import Account, Chat, ReturnDeadlineChange, ReturnSnapshot
from app.reporting import get_report_db
from app.return_f12 import save_seller_return
from app.return_workspace import claim_fields
from app.workspace_modules import get_workspace_db


ORIGIN = "http://127.0.0.1:8123"
API = "/api/workspace/return-deadline-settings"
NOW = datetime(2031, 2, 1, 9, tzinfo=timezone.utc)
STAMP = (NOW + timedelta(minutes=3)).isoformat()


def deadline(row):
    raw = json.loads(row.raw_json)
    return claim_fields(row, raw, raw)["auto_approve_at"]


@pytest.mark.parametrize("raw", [
    {"dt": "2031-02-01T10:00:00Z", "deliveryType": "FBS"},
    {"autoApproveAt": "2031-02-01T09:10:00"},
    {"autoApproveAt": STAMP, "autoApprovalDate": "2031-02-02T09:10:00Z"},
    {"productDetails": {"autoApprovalDate": STAMP}},
    {"actions": [{"autoApprovalDate": STAMP}]}, {"_crm_seller": {"fields": {"autoApproveAt": STAMP}}},
    {"claim": {"id": "different", "autoApproveAt": STAMP}},
    {"srid": "other", "autoApproveAt": STAMP}, {"autoApproveAt": STAMP, "_crm_archive": True},
    {"autoApproveAt": STAMP, "status": 1}, {"autoApproveAt": STAMP, "status": 2},
    {"autoApproveAt": STAMP, "status": 990},
    {"autoApproveAt": STAMP, "status": 0, "status_ex": 5},
    {"autoApproveAt": STAMP, "state": "closed"},
    {"autoApproveAt": STAMP, "status": 0, "statusName": "Закрыта"},
])
def test_no_countdown_from_ambiguous_dates_unrelated_fields_or_processed_claim(raw):
    candidate = ReturnSnapshot(account_id="x", request_number="claim", rid="R", source="official", raw_json=json.dumps(raw))
    assert deadline(candidate) is None


@pytest.mark.parametrize("status", [
    {}, {"status_ex": 0}, {"status": False}, {"status": 0, "state": "closed"},
    {"status": 0, "details": {"status": 2}}, {"state": "waiting", "claim": {"claimStatus": "unknown"}},
    {"status": 0, "statusName": "На рассмотрении", "request": {"statusText": "Закрыта"}},
    {"status": 0, "status_ex": 0, "details": {"statusEx": 5}},
    {"status": 0, "claim": {"decisionName": "Одобрена"}},
    {"productDetails": {"status": 0}}, {"actions": [{"state": "waiting"}]},
])
def test_deadline_requires_current_unambiguous_open_status_before_and_after_projection(status):
    raw = {"ID": "claim", "autoApproveAt": STAMP, **status}
    official = ReturnSnapshot(account_id="x", request_number="claim", source="official",
                              status="Ожидает решения", raw_json=json.dumps(raw))
    assert deadline(official) is None
    seller = ReturnSnapshot(account_id="x", request_number="claim", source="internal", raw_json="{}")
    save_seller_return(seller, {"ID": "claim", "status": 0, "autoApproveAt": STAMP}, NOW, archive=False)
    assert deadline(seller) == STAMP
    save_seller_return(seller, raw, NOW + timedelta(seconds=1), archive=False)
    assert deadline(seller) is None
    assert "autoApproveAt" not in json.loads(seller.raw_json)["_crm_seller"]["fields"]


@pytest.mark.parametrize("status", [
    {"status": 0}, {"state": "PENDING"}, {"request": {"claimStatus": "waiting"}},
    {"statusName": "На рассмотрении"}, {"status": "0", "claim": {"state": "waiting", "statusEx": 0}},
])
def test_open_status_allows_individual_deadline_for_both_sources(status):
    raw = {"ID": "claim", "autoApprovalDate": STAMP, **status}
    official = ReturnSnapshot(account_id="x", request_number="claim", source="official", raw_json=json.dumps(raw))
    assert deadline(official) == STAMP
    seller = ReturnSnapshot(account_id="x", request_number="claim", source="internal", raw_json="{}")
    save_seller_return(seller, raw, NOW, archive=False)
    assert deadline(seller) == STAMP


def test_conflicting_seller_rows_with_same_observation_withdraw_clock_until_fresh_confirmation():
    seller = ReturnSnapshot(account_id="x", request_number="claim", source="internal", raw_json="{}")
    active = {"ID": "claim", "status": 0, "autoApproveAt": STAMP}
    for row, expected in [(active, STAMP), ({**active, "state": "closed"}, None), (active, None)]:
        save_seller_return(seller, row, NOW, archive=False)
        assert deadline(seller) == expected
    save_seller_return(seller, active, NOW + timedelta(seconds=1), archive=False)
    assert deadline(seller) == STAMP


def test_seller_deadline_changes_disappears_and_late_capture_cannot_revive_it():
    candidate = ReturnSnapshot(account_id="x", request_number="claim", source="internal", raw_json="{}")
    base = {"ID": "claim", "srID": "R", "status": 0}
    for sequence, extra, archive, expected in [
        (0, {"autoApprovalDate": STAMP}, False, STAMP),
        (2, {"autoApproveAt": "2031-02-03T10:00:00Z"}, False, "2031-02-03T10:00:00Z"),
        (3, {}, False, None),
        (1, {"autoApproveAt": STAMP}, False, None),
        (4, {"autoApproveAt": STAMP}, False, STAMP),
        (5, {"autoApproveAt": STAMP}, True, None),
    ]:
        save_seller_return(candidate, {**base, **extra}, NOW + timedelta(hours=sequence), archive=archive)
        assert deadline(candidate) == expected


@pytest.fixture
def crm(tmp_path, monkeypatch):
    db_url = f"sqlite:///{tmp_path / 'deadlines.db'}"
    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as db:
        for i, cabinet in enumerate(("zhelezoglo", "darashina"), 1):
            db.add(Account(id=cabinet, name=cabinet, token_env="TEST"))
            db.add(Chat(account_id=cabinet, id=i, wb_chat_id="buyer", raw_json='{"goodCard":{"rid":"R"}}'))
            db.add(ReturnSnapshot(account_id=cabinet, request_number="claim", rid="R", source="official",
                                  raw_json=json.dumps({"id": "claim", "srid": "R", "status": 0, "autoApproveAt": STAMP})))

    def database():
        with sessions() as db:
            yield db

    cfg = Settings(_env_file=None, app_mode="live", database_url=db_url, backup_enabled=False,
                   active_accounts="zhelezoglo,darashina")
    monkeypatch.setattr(main, "auth_session_factory", sessions)
    monkeypatch.setattr(main, "settings", cfg)
    monkeypatch.setattr(workspace_modules, "get_settings", lambda: cfg)
    monkeypatch.setattr(main, "account_token", lambda *_: "")
    monkeypatch.setattr(services, "account_token", lambda *_: "")
    for dep in (main.get_db, get_workspace_db, get_report_db):
        monkeypatch.setitem(main.app.dependency_overrides, dep, database)
    client = TestClient(main.app, base_url=ORIGIN)
    yield client, sessions
    client.close()
    engine.dispose()


def test_threshold_is_shared_persistent_and_manager_only(crm, sign_in_pilot):
    boss, sessions = crm
    assert boss.get(API).status_code == 401
    update = {"minutes": 10, "revision": 0}
    assert boss.put(API, json=update).status_code == 401
    sign_in_pilot(boss, sessions, "manager")
    assert boss.put(API, json=update).status_code == 403
    sign_in_pilot(boss, sessions, "owner")
    assert boss.post("/api/auth/users", json={"login": "worker", "display_name": "Сотрудник", "role": "employee",
                                             "password": "offline-test-worker"}).status_code == 201
    worker = TestClient(main.app, base_url=ORIGIN)
    try:
        assert worker.post("/api/auth/login", json={"login": "worker", "password": "offline-test-worker"}).is_success
        assert worker.get(API).json() == {"minutes": None, "revision": 0, "editable": False}
        assert worker.put(API, json=update).status_code == 403
        assert boss.put(API, json=update, headers={"Origin": "http://foreign.invalid"}).status_code == 403
        for invalid in [0, -1, 1.5, True, "7"]:
            assert boss.put(API, json={**update, "minutes": invalid}).status_code == 422
        assert boss.put(API, json=update).json() == {"minutes": 10, "revision": 1, "editable": True}
        assert boss.put(API, json=update).json()["revision"] == 1
        assert boss.put(API, json={"minutes": 20, "revision": 0}).status_code == 409
        for i, cabinet in enumerate(("zhelezoglo", "darashina"), 1):
            view = worker.get("/api/workspace/returns", params={"account_id": cabinet}).json()
            case = worker.get(f"/api/chats/{i}/case-card", params={"account_id": cabinet}).json()
            assert view["deadline_warning"] == {"minutes": 10, "revision": 1, "editable": False}
            assert view["items"][0]["auto_approve_at"] == case["case_context"]["return_details"]["auto_approve_at"] == STAMP
            assert case["return"]["deadline_warning"] == {"minutes": 10, "revision": 1}
        assert boss.put(API, json={"minutes": None, "revision": 1}).json()["revision"] == 2
        assert worker.get(API).json()["minutes"] is None
        with sessions() as db:
            entries = db.scalars(select(ReturnDeadlineChange).order_by(ReturnDeadlineChange.id)).all()
            assert [x.minutes for x in entries] == [10, None] and all(x.actor_user_id for x in entries)
    finally:
        worker.close()


def test_browser_timer_changes_without_reload_and_clears_after_closure(crm, sign_in_pilot):
    pytest.importorskip("playwright")
    from playwright.sync_api import expect, sync_playwright

    client, sessions = crm
    cookie = sign_in_pilot(client, sessions, "owner")
    errors = []

    def local(route):
        req = route.request
        target = urlsplit(req.url)
        if target.netloc != "127.0.0.1:8123":
            errors.append(target.hostname)
            return route.abort()
        client.cookies.clear()
        res = client.request(req.method, target.path + "?" + target.query, headers=req.all_headers(),
                             content=req.post_data_buffer, follow_redirects=False)
        headers = dict(res.headers)
        headers.pop("content-length", None)
        route.fulfill(status=res.status_code, headers=headers, body=res.content)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        context = browser.new_context(viewport={"width": 1100, "height": 850}, service_workers="block")
        context.add_cookies([cookie])
        context.route("**/*", local)
        page = context.new_page()
        page.set_default_timeout(8_000)
        page.clock.install(time=NOW)
        page.clock.pause_at(NOW + timedelta(seconds=5))
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(ORIGIN + "/workspace?section=returns&account_id=zhelezoglo")
        clock = page.locator("[data-return-deadline]")
        card = page.locator("[data-return-id=claim]")
        expect(clock).to_have_text("00:02:55", timeout=12_000)
        expect(page.locator(".return-deadline-soon")).to_have_count(0)
        settings = page.locator("[data-deadline-settings]")
        settings.locator("summary").click()
        settings.locator("input").fill("2")
        settings.get_by_role("button", name="Сохранить").click()
        expect(settings.get_by_role("status")).to_have_text("Сохранено.")
        page.clock.fast_forward(55_000)
        expect(page.locator("[data-return-id=claim].return-deadline-soon")).to_have_count(1)
        expect(clock).to_have_text("00:02:00")
        card.locator("[data-open-return]").click()
        expect(page.locator(".return-detail.return-deadline-soon")).to_have_count(1)
        page.clock.fast_forward(120_000)
        expect(clock).to_have_text("срок WB истёк")
        expect(page.locator(".return-deadline-soon")).to_have_count(0)
        expect(page.locator(".return-detail")).to_contain_text("На рассмотрении")
        with sessions.begin() as db:
            row = db.scalar(select(ReturnSnapshot).where(ReturnSnapshot.account_id == "zhelezoglo"))
            row.raw_json = json.dumps({"id": "claim", "srid": "R", "status": 0, "autoApproveAt": (NOW + timedelta(minutes=4)).isoformat()})
        # Opening a claim leaves keyboard focus on the toolbar. Its background read
        # must still update dates without moving focus or replacing an open form.
        page.clock.fast_forward(30_000)
        expect(page.locator(".return-detail.return-deadline-soon")).to_have_count(1)
        with sessions.begin() as db:
            row = db.scalar(select(ReturnSnapshot).where(ReturnSnapshot.account_id == "zhelezoglo"))
            row.raw_json = json.dumps({"id": "claim", "srid": "R", "status": 0})
        page.clock.fast_forward(30_000)
        expect(clock).to_have_count(0)
        expect(page.locator(".return-deadline-soon")).to_have_count(0)
        expect(page.locator(".return-detail")).to_contain_text("На рассмотрении")
        # The same request number in the second cabinet still has its own live time.
        with sessions.begin() as db:
            row = db.scalar(select(ReturnSnapshot).where(ReturnSnapshot.account_id == "darashina"))
            row.raw_json = json.dumps({"id": "claim", "srid": "R", "status": 0,
                                       "autoApproveAt": (NOW + timedelta(minutes=5)).isoformat()})
            z = db.scalar(select(ReturnSnapshot).where(ReturnSnapshot.account_id == "zhelezoglo"))
            z.raw_json = json.dumps({"id": "claim", "srid": "R", "status": 2, "autoApproveAt": STAMP})
        page.clock.fast_forward(30_000)
        expect(page.locator(".return-detail")).to_contain_text("Одобрена")
        expect(clock).to_have_count(0)
        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(ORIGIN + "/?account_id=darashina&chat_id=2")
        expect(page.locator("#headerReturn")).to_be_visible()
        page.locator("#headerReturn").click()
        expect(page.locator("[data-return-deadline-card].return-deadline-soon")).to_be_visible()
        expect(clock).to_have_text("00:00:30")
        page.clock.fast_forward(30_000)
        expect(clock).to_have_text("срок WB истёк")
        expect(page.locator(".return-deadline-soon")).to_have_count(0)
        assert not errors
        context.close()
        browser.close()
