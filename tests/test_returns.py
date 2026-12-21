import asyncio
import base64
import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import main as main_module
from app.config import Settings
from app.database import Base
from app.models import Account, CabinetWritePermission, Chat, InternalWbAccountBinding, ReturnActionLog, ReturnSnapshot, User
from app.return_decisions import ReturnDecisionBody, _reserve
from app.user_auth import AUTH_COOKIE, issue_session
from app.wb_case_client import WBCaseClient, WBCaseHTTPError
from app.wb_client import WBAPIError, network_error_message


NUMBER = "3a200000-0000-4000-8000-000000000001"
SELLER = "b3c00000-0000-4000-8000-000000000001"
OTHER = "b3c00000-0000-4000-8000-000000000002"
PATH = f"/api/workspace/returns/zhelezoglo/{NUMBER}/decision"


def token(sid=SELLER, mask=1 << 11):
    payload = json.dumps({"sid": sid, "exp": 4102444800, "s": mask}).encode()
    return "test." + base64.urlsafe_b64encode(payload).decode().rstrip("=") + ".test"


def claim(status=0, actions=None):
    return {"id": NUMBER, "srid": "test-rid", "status": status,
            "actions": ["approvecc1", "rejectcustom", "approve-unlisted"] if actions is None else actions}


class FakeCaseClient:
    def __init__(self):
        self.current = claim()
        self.archive = None
        self.patch_error = None
        self.next_archive = claim(2, [])
        self.writes = []
        self.reads = []

    def verify_case_quota(self, account_id, settings, kind, *, read_only=False):
        assert kind == "return"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def get_return_claim(self, number, *, is_archive):
        self.reads.append((number, is_archive))
        return self.archive if is_archive else self.current

    async def answer_return_claim(self, number, action, comment):
        self.writes.append((number, action, comment))
        if self.patch_error:
            raise self.patch_error
        self.archive = self.next_archive
        return {}


@pytest.fixture
def crm(tmp_path, monkeypatch):
    # These synthetic write scenarios start after independent quota confirmation.
    monkeypatch.setattr("app.product_report_access.cached_case_seller", lambda *_: True)
    engine = create_engine(f"sqlite:///{tmp_path / 'returns.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    settings = Settings(_env_file=None, app_mode="live", allow_return_actions=True, wb_token_zhelezoglo=token(),
                        wb_token_darashina=token(OTHER))
    fake = FakeCaseClient()
    with factory() as db:
        for account, sid in [("zhelezoglo", SELLER), ("darashina", OTHER)]:
            db.add(Account(id=account, name=account, token_env="TEST_TOKEN"))
            db.flush()
            db.add(InternalWbAccountBinding(account_id=account, supplier_id=sid))
            db.add(ReturnSnapshot(account_id=account, request_number=NUMBER, rid="test-rid",
                                  status="Ожидает решения", raw_json=json.dumps({**claim(), "_crm_archive": False})))
        chat = Chat(account_id="zhelezoglo", wb_chat_id="test-chat", article="123", is_demo=False,
                    raw_json=json.dumps({"goodCard": {"rid": "test-rid", "nmID": 123}}))
        user = User(login="test-user", display_name="Test", role="employee", active=True,
                    password_salt="-", password_hash="-")
        db.add_all([chat, user])
        db.flush()
        cookie = issue_session(db, user)
        db.commit()
        chat_path = f"/api/chats/{chat.id}/return-decision"

    def override_db():
        with factory() as db:
            yield db

    monkeypatch.setattr(main_module, "settings", settings)
    monkeypatch.setattr(main_module, "auth_session_factory", factory)
    monkeypatch.setattr(main_module, "WBCaseClient", lambda *_args: fake)
    main_module.app.dependency_overrides[main_module.get_db] = override_db
    client = TestClient(main_module.app)
    client.cookies.set(AUTH_COOKIE, cookie)
    try:
        yield client, chat_path, factory, settings, fake
    finally:
        client.close()
        main_module.app.dependency_overrides.pop(main_module.get_db, None)
        engine.dispose()


def body(code="approvecc1", decision="approve", comment=""):
    return {"decision": decision, "action_code": code, "comment": comment, "confirmation": NUMBER}


def test_return_requires_local_login_flag_bound_write_token_and_confirmation(crm):
    client, _, _, settings, fake = crm
    assert client.get(PATH).json()["enabled"]
    assert TestClient(main_module.app).post(PATH, json=body()).status_code == 401
    assert client.post(PATH, json=body(), headers={"Origin": "https://example.invalid"}).status_code == 403
    assert client.post(PATH, json={**body(), "confirmation": "different"}).status_code == 409
    settings.allow_return_actions = False
    assert client.post(PATH, json=body()).status_code == 403
    assert not client.get(PATH).json()["enabled"]
    settings.allow_return_actions = True
    for invalid in [token(OTHER), token(mask=1 << 7), token(mask=(1 << 11) | (1 << 30)), "invalid"]:
        settings.wb_token_zhelezoglo = invalid
        assert client.post(PATH, json=body()).status_code == 403
    assert not fake.reads and not fake.writes


def test_server_return_permission_is_account_scoped_and_checked_after_preflight(crm):
    client, _, factory, settings, fake = crm
    settings.public_origin = "https://crm.example.test"
    assert not client.get(PATH).json()["enabled"]
    assert client.post(PATH, json=body()).status_code == 403
    with factory.begin() as db:
        db.add(CabinetWritePermission(account_id="zhelezoglo", kind="return", enabled=True))
    assert client.get(PATH).json()["enabled"]
    other_path = PATH.replace("zhelezoglo", "darashina")
    assert client.post(other_path, json=body()).status_code == 403
    original = fake.get_return_claim

    async def revoke(number, *, is_archive):
        response = await original(number, is_archive=is_archive)
        with factory.begin() as db:
            db.get(CabinetWritePermission, ("zhelezoglo", "return")).enabled = False
        return response

    fake.get_return_claim = revoke
    assert client.post(PATH, json=body()).status_code == 403
    assert len(fake.reads) == 1 and not fake.writes
    with factory() as db:
        assert db.query(ReturnActionLog).count() == 0


def test_missing_quota_proof_disables_return_and_prevents_wb_call(crm, monkeypatch):
    client, _, factory, _, fake = crm
    monkeypatch.setattr("app.product_report_access.cached_case_seller", lambda *_: False)
    assert not client.get(PATH).json()["enabled"]
    assert client.post(PATH, json=body()).status_code == 409
    assert not fake.reads and not fake.writes
    with factory() as db:
        assert db.query(ReturnActionLog).count() == 0


@pytest.mark.parametrize("data", [body("rejectcustom", "reject"), body("rejectcustom", "reject", "short"),
                                  body("approvecc1", "approve", "short"), body("rejectcustom", "approve", "Длинная причина"),
                                  body("approve-unlisted")])
def test_local_input_is_validated_before_wb(crm, data):
    client, _, _, _, fake = crm
    assert client.post(PATH, json=data).status_code == 422
    assert not fake.reads and not fake.writes


def test_success_from_chat_prevents_repeat_in_workspace_and_keeps_cabinets_separate(crm):
    client, chat_path, factory, _, fake = crm
    response = client.post(chat_path, json=body())
    assert response.status_code == 200, response.text
    assert response.json()["verified"]
    assert client.post(PATH, json=body()).status_code == 409
    assert fake.writes == [(NUMBER, "approvecc1", "")]
    assert fake.reads == [(NUMBER, False), (NUMBER, True)]
    view = client.get(PATH).json()
    assert not view["enabled"] and view["result"]["status"] == "verified"
    assert client.get(PATH.replace("zhelezoglo", "darashina")).json()["enabled"]
    with factory() as db:
        log = db.query(ReturnActionLog).one()
        assert log.status == "verified" and json.loads(log.response_json)["actor_user_id"]
        saved = db.query(ReturnSnapshot).filter_by(account_id="zhelezoglo").one()
        assert json.loads(saved.raw_json)["status"] == 2 and saved.read_only


def test_ret07_decision_manual_payments_and_void_across_claim_report_and_summary(crm, monkeypatch, two_synthetic_accounts):
    from app.models import ManagerReportOperation
    from app.reporting import get_report_db
    from app.workspace_modules import get_workspace_db

    client, _, factory, _, fake = crm
    overrides = main_module.app.dependency_overrides
    for dependency in (get_report_db, get_workspace_db):
        monkeypatch.setitem(overrides, dependency, overrides[main_module.get_db])
    with factory() as db:
        db.add(Chat(account_id="darashina", wb_chat_id="second-buyer", article="123",
                    raw_json=json.dumps({"goodCard": {"rid": "test-rid", "nmID": 123}})))
        db.commit()

    def card(account):
        response = client.get("/api/workspace/returns", params={"account_id": account, "request_number": NUMBER})
        response.raise_for_status()
        item, = response.json()["items"]
        return item

    def report_for(account):
        chat_id = card(account)["chat_id"]
        assert chat_id is not None
        response = client.post(f"/api/chats/{chat_id}/reports", json={"account_id": account})
        response.raise_for_status()
        return response.json()["id"]

    def totals(account):
        response = client.get("/api/report-summary", params={"account_id": account})
        response.raise_for_status()
        summary = response.json()
        return summary["operation_count"], summary["operation_amount_kopecks"]

    def payment(report_id, account, key, amount):
        response = client.post(f"/api/reports/{report_id}/operations", json={
            "account_id": account, "client_key": key, "operation_date": "2026-12-04",
            "operation_type": "in_lk", "amount_kopecks": amount, "return_request_number": NUMBER,
            "order_rid": "test-rid",
        })
        response.raise_for_status()
        return response.json()["id"]

    def linked_ids(account):
        return [r["id"] for r in card(account)["reports"]]

    primary, other = "zhelezoglo", "darashina"
    primary_report, other_report = report_for(primary), report_for(other)
    other_op = payment(other_report, other, "manual-first", 17_30)
    assert totals(primary) == (0, 0) and totals(other) == totals("all") == (1, 17_30)
    assert linked_ids(primary) == [] and linked_ids(other) == [other_report]

    decision = client.post(PATH, json=body())
    decision.raise_for_status()
    assert decision.json()["verified"] and len(fake.writes) == 1
    assert card(primary)["decision_label"] == "Одобрена" and card(other)["decision_label"] is None
    assert totals(primary) == (0, 0) and totals(other) == totals("all") == (1, 17_30)
    with factory() as db:
        assert db.query(ManagerReportOperation.id).all() == [(other_op,)]

    first = payment(primary_report, primary, "manual-first", 110_10)
    second = payment(primary_report, primary, "manual-second", 75_05)
    assert payment(primary_report, primary, "manual-first", 110_10) == first
    saved = client.patch(f"/api/reports/{primary_report}", json={
        "account_id": primary, "status": "complete", "return_request_number": NUMBER,
    })
    saved.raise_for_status()
    operations = saved.json()["operations"]
    assert len(operations) == 2
    assert {op["id"]: op["amount_kopecks"] for op in operations} == {first: 110_10, second: 75_05}
    assert linked_ids(primary) == [primary_report] and linked_ids(other) == [other_report]
    assert totals(primary) == (2, 185_15) and totals(other) == (1, 17_30) and totals("all") == (3, 202_45)

    void = client.post(f"/api/reports/{primary_report}/operations/{first}/void", json={"account_id": primary})
    void.raise_for_status()
    assert void.json()["voided_at"]
    detail = client.get(f"/api/reports/{primary_report}", params={"account_id": primary})
    detail.raise_for_status()
    assert [op["id"] for op in detail.json()["operations"] if not op["voided_at"]] == [second]
    assert client.get(f"/api/reports/{primary_report}", params={"account_id": other}).status_code == 404
    assert linked_ids(primary) == [primary_report] and linked_ids(other) == [other_report]
    assert totals(primary) == (1, 75_05) and totals(other) == (1, 17_30) and totals("all") == (2, 92_35)


@pytest.mark.parametrize("fresh", [None, claim(1), claim(0, []), {**claim(), "id": "another"}])
def test_fresh_claim_required(crm, fresh):
    client, _, factory, _, fake = crm
    fake.current = fresh
    assert client.post(PATH, json=body()).status_code == 409
    assert not fake.writes
    with factory() as db:
        assert db.query(ReturnActionLog).count() == 0


@pytest.mark.parametrize("error,status", [(TimeoutError(), "indeterminate"), (None, "accepted_unverified")])
def test_uncertain_attempt_cannot_be_replayed(crm, error, status):
    client, _, _, _, fake = crm
    fake.patch_error = error
    fake.next_archive = claim(1)  # inconsistent outcome, cannot verify approval
    result = client.post(PATH, json=body())
    assert result.status_code == (502 if error else 200)
    assert client.get(PATH).json()["result"]["status"] == status
    assert client.post(PATH, json=body()).status_code == 409
    assert len(fake.writes) == 1


def test_known_refusal_is_recorded_and_allows_explicit_corrected_submission(crm):
    client, _, _, _, fake = crm
    fake.patch_error = WBCaseHTTPError(400, "validation error")
    assert client.post(PATH, json=body()).status_code == 502
    assert client.get(PATH).json()["result"]["status"] == "refused"
    fake.patch_error = None
    assert client.post(PATH, json=body(comment="Согласовано")).json()["verified"]
    assert len(fake.writes) == 2


def test_reconsider_only_documented_approval_after_verified_refusal(crm):
    client, _, _, _, fake = crm
    fake.next_archive = claim(1, ["rejectcustom", "autorefund1", "confirmreturngoodcc1", "unknown"])
    assert client.post(PATH, json=body("rejectcustom", "reject", "Укажите детали")).json()["verified"]
    view = client.get(PATH).json()
    assert view["enabled"] and view["stage"] == "reconsider"
    assert [a["code"] for a in view["actions"]] == ["autorefund1"]
    fake.next_archive = claim(2, [])
    assert client.post(PATH, json=body("autorefund1", comment="Лишний текст")).status_code == 422
    assert client.post(PATH, json=body("autorefund1")).json()["verified"]
    assert client.post(PATH, json=body("autorefund1")).status_code == 409
    assert len(fake.writes) == 2 and fake.reads[-2:] == [(NUMBER, True), (NUMBER, True)]


def test_atomic_reservation_allows_one_writer(crm):
    _, _, factory, _, _ = crm
    with factory() as db:
        sid = db.query(ReturnSnapshot.id).filter_by(account_id="zhelezoglo").scalar()
    def reserve():
        with factory() as db:
            try:
                _reserve(db, sid, "zhelezoglo", NUMBER, ReturnDecisionBody(**body()), {"stage": "review"}, 0)
                return True
            except HTTPException as exc:
                assert exc.status_code == 409
                return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: reserve(), range(2))) == [False, True]


@pytest.mark.parametrize("error,expected", [(None, "verified"), (TimeoutError(), "indeterminate")])
def test_later_official_read_reconciles_received_reply_and_preserves_uncertain_origin(crm, monkeypatch, error, expected):
    from app import case_services

    client, _, factory, settings, fake = crm
    fake.patch_error = error
    fake.next_archive = None
    client.post(PATH, json=body())
    async def read_page(*, is_archive, offset):
        assert offset == 0
        return ([claim(2, [])], 1) if is_archive else ([], 0)
    fake.return_claim_page = read_page
    monkeypatch.setattr(case_services, "WBCaseClient", lambda *_args: fake)
    with factory() as db:
        from datetime import timedelta
        from app.models import SyncState, utcnow
        first = asyncio.run(case_services.sync_return_cache(db, settings, "zhelezoglo", token()))
        assert first["returns"] == 0 and first["partial"]
        db.query(SyncState).filter_by(account_id="zhelezoglo", source="returns").one().last_sync_at = utcnow() - timedelta(hours=2)
        db.commit()
        assert asyncio.run(case_services.sync_return_cache(db, settings, "zhelezoglo", token()))["returns"] == 1
    result = client.get(PATH).json()["result"]
    assert result["status"] == expected
    assert result["observed_wb_status"] == 2 and result["observed_at"]
    assert client.post(PATH, json=body()).status_code == 409
    assert len(fake.writes) == 1


def test_network_error_names_domain_and_reason():
    request = httpx.Request("GET", "https://returns-api.wildberries.ru/api/v1/claims")
    error = httpx.ConnectError("getaddrinfo failed", request=request)

    message = network_error_message("Возвраты", str(request.url), error)

    assert "returns-api.wildberries.ru" in message
    assert "DNS" in message


def test_return_patch_is_never_retried_automatically():
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, json={"error": "temporary"})

    async def run():
        client = WBCaseClient(
            "token",
            "https://feedbacks-api.wildberries.ru",
            "https://marketplace-api.wildberries.ru",
            "https://returns-api.wildberries.ru",
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), headers=client.headers) as http_client:
            client._client = http_client
            with pytest.raises(WBAPIError):
                await client.answer_return_claim("claim-1", "approvecc1", "")

    asyncio.run(run())

    assert calls == 1

def test_exact_wb_return_request_and_optional_comment():
    client = WBCaseClient("test", "https://feedbacks.invalid", "https://marketplace.invalid")
    calls = []
    async def request(method, url, label, *, retry, **kwargs):
        calls.append((method, url.rsplit("/", 1)[-1], retry, kwargs))
        return {"claims": [{"id": "unrelated"}, claim()]} if method == "GET" else {}
    client._request = request
    assert asyncio.run(client.get_return_claim(NUMBER, is_archive=False))["id"] == NUMBER
    asyncio.run(client.answer_return_claim(NUMBER, "approvecc1"))
    asyncio.run(client.answer_return_claim(NUMBER, "rejectcustom", "Длинная причина"))
    assert calls == [
        ("GET", "claims", False, {"params": {"id": NUMBER, "is_archive": "false"}}),
        ("PATCH", "claim", False, {"json": {"id": NUMBER, "action": "approvecc1"}}),
        ("PATCH", "claim", False, {"json": {"id": NUMBER, "action": "rejectcustom", "comment": "Длинная причина"}}),
    ]
