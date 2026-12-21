import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import database, sales_report, services
from app.config import Settings
from app.finance_sales_schedule import SOURCE, refresh_once
from app.models import Account, InternalWbAccountBinding
from app.source_status import source_panel
from tools import sync_order_sales as cli


SID = "00000000-0000-0000-0000-000000000123"
START, END = "2026-11-02", "2026-11-08"


def token(sid=SID, acc=3):
    data = json.dumps({"sid": sid, "exp": 4102444800, "acc": acc, "t": False, "for": "self"}).encode()
    return "test." + base64.urlsafe_b64encode(data).decode().rstrip("=") + ".private"


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    cfg = Settings(_env_file=None, host="127.0.0.1", database_url=f"sqlite:///{tmp_path / 'import.db'}",
                   active_accounts="zhelezoglo", app_mode="live", allow_send_messages=False,
                   allow_return_actions=False, allow_review_answers=False, allow_question_answers=False)
    engine = create_engine(cfg.database_url)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    database.Base.metadata.create_all(engine)
    with factory.begin() as db:
        db.add(Account(id=cli.ACCOUNT, token_env="UNUSED", name="Тест"))
        db.add(InternalWbAccountBinding(account_id=cli.ACCOUNT, supplier_id=SID))
    fake = SimpleNamespace(settings=cfg, pages=[], calls=[], saved=[], headers={}, now=datetime(2026, 12, 7, tzinfo=timezone.utc))
    from app import wb_rate_limits
    fake.unverified_tier = wb_rate_limits.wb_quota_tier
    # The provider is intercepted below; only this fixture gets an independent synthetic confirmation.
    monkeypatch.setattr(wb_rate_limits, "wb_quota_tier", lambda value: "personal" if value == token() else fake.unverified_tier(value))

    class Client:
        def __init__(self, *, trust_env, follow_redirects, timeout):
            assert trust_env is False and follow_redirects is False and timeout > 0

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def post(self, url, *, headers, json):
            assert url == "https://finance-api.wildberries.ru/api/finance/v1/sales-reports/detailed"
            assert headers == {"Authorization": token()}
            fake.calls.append((fake.now, json))
            status, data = fake.pages.pop(0)
            return SimpleNamespace(status_code=status, json=lambda: data, headers=fake.headers)

    def save(db, account, supplier, rows, observed_at):
        assert (account, supplier, observed_at) == (cli.ACCOUNT, SID, fake.now)
        fake.saved.append(rows)
        return {"added": len(rows)}

    monkeypatch.setattr(cli, "get_settings", lambda: cfg)
    monkeypatch.setattr(cli, "httpx", SimpleNamespace(Client=Client))
    monkeypatch.setattr(cli, "_now", lambda: fake.now)
    monkeypatch.setattr(cli, "time", SimpleNamespace(sleep=lambda n: setattr(fake, "now", fake.now + timedelta(seconds=n))))
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(services, "account_token", lambda cfg, account: token() if account == cli.ACCOUNT else "")
    monkeypatch.setattr(sales_report, "save_sales_page", save)
    try:
        yield fake
    finally:
        engine.dispose()


def test_cursor_limit_resume_cooldown_and_empty_response(pilot):
    pilot.pages = [(200, [{"reportId": 77, "rrdId": 3}]), (200, {"data": [{"reportId": 77, "rrdId": "9"}]}),
                   (200, [{"reportId": 77, "rrdId": 21}]), (204, None)]
    assert cli.sync(START, END) == {"status": "page_limit", "pages": 3, "rows": 3, "added": 3,
                                   "updated": 0, "conflicts": 0, "next_rrd_id": 21}
    assert cli.sync(START, END, 21)["status"] == "cooldown_62_seconds"
    pilot.now += timedelta(seconds=62)
    assert cli.sync(START, END, 21)["status"] == "complete"
    assert [body["rrdId"] for _, body in pilot.calls] == [0, 3, 9, 21]
    assert all((b[0] - a[0]).total_seconds() >= 62 for a, b in zip(pilot.calls, pilot.calls[1:]))
    assert pilot.calls[0][1] == {"dateFrom": START, "dateTo": END, "period": "weekly", "limit": 100000,
                                "rrdId": 0, "fields": cli.FIELDS}


@pytest.mark.parametrize("attr,value", [
    ("active_accounts", "zhelezoglo,darashina"), ("allow_send_messages", True),
    ("allow_return_actions", True), ("allow_review_answers", True), ("allow_question_answers", True),
    ("host", "0.0.0.0"), ("app_mode", "demo"), ("database_url", "sqlite://///server/share/file.db"),
])
def test_only_local_read_only_pilot(pilot, attr, value):
    setattr(pilot.settings, attr, value)
    assert cli.sync(START, END)["status"] == "local_read_only_pilot_required"
    assert not pilot.calls


def test_server_schedule_requires_opt_in_and_keeps_cli_read_only(pilot):
    settings = pilot.settings
    settings.public_origin = "https://crm.example.com"
    settings.require_existing_database = True
    settings.finance_sales_auto_refresh = True
    settings.allow_send_messages = True
    settings.allow_review_answers = True
    settings.allow_question_answers = True
    settings.allow_return_actions = True
    pilot.now += timedelta(hours=8)
    pilot.pages = [(204, None)]

    def run():
        return asyncio.run(refresh_once(database.SessionLocal, settings, clock=lambda: pilot.now))

    assert run() == "disabled"
    assert not pilot.calls
    settings.finance_sales_server_refresh = True
    assert cli.sync(START, END)["status"] == "local_read_only_pilot_required"
    assert run() == "next_window"
    assert len(pilot.calls) == 1
    assert pilot.calls[0][1]["rrdId"] == 0

    settings.finance_sales_server_refresh = False
    with database.SessionLocal() as db:
        panel = source_panel(db, settings, manager=True, now=pilot.now)
    finance = next(s for s in panel["accounts"][0]["sources"] if s["id"] == SOURCE)
    assert finance["status"] == "idle"
    assert finance["result_label"] == "Обновление выключено"
    assert finance["last_attempt_at"] is not None


@pytest.mark.parametrize("attr,value", [
    ("require_existing_database", False), ("host", "0.0.0.0"),
    ("active_accounts", "zhelezoglo,darashina"), ("database_url", "sqlite://///server/share/file.db"),
    ("database_url", "sqlite:///file:remote.db?uri=true"), ("database_url", "sqlite:///:memory:"),
])
def test_server_schedule_refuses_unsafe_configuration(pilot, attr, value):
    settings = pilot.settings
    settings.public_origin = "https://crm.example.com"
    settings.require_existing_database = True
    settings.finance_sales_auto_refresh = settings.finance_sales_server_refresh = True
    setattr(settings, attr, value)
    assert cli.sync(START, END, scheduled=True)["status"] == "finance_schedule_disabled"
    assert not pilot.calls


@pytest.mark.parametrize("credential", [token(acc=1), token(sid=SID[:-1]+"4"), "", "bad-token"])
def test_invalid_scope_and_basic_token_never_sent(pilot, monkeypatch, credential):
    monkeypatch.setattr(services, "account_token", lambda *_: credential)
    assert cli.sync(START, END)["status"] in {"unconfirmed_token", "unconfirmed_token_quota", "test_token_rejected"}
    assert not pilot.calls


def test_repeated_page_is_not_saved_and_cli_never_echoes_error_body(pilot, capsys):
    pilot.pages = [(200, [{"reportId": 77, "rrdId": 45}]), (200, [{"reportId": 77, "rrdId": 45}]), (403, {"error": token()})]
    result = cli.sync(START, END)
    assert result["status"] == "invalid_cursor" and result["next_rrd_id"] == 45 and len(pilot.saved) == 1
    pilot.now += timedelta(seconds=62)
    assert cli.main(["--date-from", START, "--date-to", END, "--rrd-id", "45"]) == 1
    out = capsys.readouterr()
    assert json.loads(out.out)["http_status"] == 403
    assert token() not in out.out + out.err and SID not in out.out + out.err


def test_failed_save_does_not_advance_cursor_or_echo_exception(pilot, monkeypatch):
    def failure(*_):
        raise ValueError(token())
    monkeypatch.setattr(sales_report, "save_sales_page", failure)
    pilot.pages = [(200, [{"reportId": 77, "rrdId": 77}])]
    assert cli.sync(START, END, 55) == {"pages": 0, "rows": 0, "added": 0, "updated": 0, "conflicts": 0,
                                      "next_rrd_id": 55, "status": "import_failed"}


def test_rate_limit_survives_another_invocation(pilot):
    pilot.headers = {"Retry-After": "7200"}
    pilot.pages = [(429, {"private": token()}), (204, None)]
    result = cli.sync(START, END, 55)
    assert result["status"] == "wb_rate_limited" and result["next_rrd_id"] == 55
    assert datetime.fromisoformat(result["retry_at"]) == pilot.now + timedelta(hours=2)
    pilot.now += timedelta(seconds=62)
    assert cli.sync(START, END, 55)["status"] == "cooldown_62_seconds"
    assert len(pilot.calls) == 1
    pilot.now += timedelta(seconds=7200-62)
    assert cli.sync(START, END, 55)["status"] == "complete"
    assert len(pilot.calls) == 2


def test_missing_report_identity_is_not_committed(pilot):
    pilot.pages = [(200, [{"rrdId": 99}])]
    result = cli.sync(START, END, 55)
    assert result["status"] == "invalid_report_identity"
    assert result["next_rrd_id"] == 55 and not pilot.saved


def test_wb_rate_limit_header_is_observed(pilot):
    pilot.headers = {"X-Ratelimit-Retry": "7200", "Retry-After": "62"}
    pilot.pages = [(429, {})]
    result = cli.sync(START, END)
    assert datetime.fromisoformat(result["retry_at"]) == pilot.now + timedelta(hours=2)


@pytest.mark.parametrize("credential", [token(), token(acc=2), token(acc=1)])
def test_finance_import_never_trusts_token_claims_for_quota(pilot, monkeypatch, credential):
    from app import wb_rate_limits
    monkeypatch.setattr(wb_rate_limits, "wb_quota_tier", pilot.unverified_tier)
    monkeypatch.setattr(services, "account_token", lambda *_: credential)
    result = cli.sync(START, END)
    assert result["status"] in {"unconfirmed_token_quota", "test_token_rejected"}
    assert not pilot.calls
