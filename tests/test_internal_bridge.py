import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.internal_bridge import BridgeError, clear_observations, ingest, pair, purge_observations, sanitize
from app.internal_adapters import CATALOG_CAPTURES, SELLER_REVIEWS_HOST
from app.models import Account, InternalWbEndpointSchema, InternalWbObservation
from app.workspace_modules import _source_states
from app import main as main_module
from app.config import Settings


def session_factory():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return Session(engine, expire_on_commit=False)


def payload(account="pobeda", supplier="sid-pobeda"):
    return {
        "event_id": "event-1",
        "account_id": account,
        "supplier_id": supplier,
        "source_key": "discovery",
        "request": {"host": "seller-reviews.wildberries.ru", "path": "/real/path", "method": "GET"},
        "response": {"feedbackId": "f1", "status": "temporarily_hidden", "authorizev3": "secret", "nested": {"cookie": "secret"}},
    }


def test_unpaired_supplier_is_rejected_and_duplicate_is_idempotent():
    with session_factory() as session:
        session.add_all([Account(id="pobeda", name="P", token_env="P"), Account(id="z", name="Z", token_env="Z")])
        session.commit()
        with pytest.raises(BridgeError, match="unpaired_supplier"):
            ingest(session, payload(), allowed_hosts={"seller-reviews.wildberries.ru"}, max_bytes=100000)
        pair(session, "pobeda", "sid-pobeda")
        created, first_id = ingest(session, payload(), allowed_hosts={"seller-reviews.wildberries.ru"}, max_bytes=100000)
        repeated, second_id = ingest(session, payload(), allowed_hosts={"seller-reviews.wildberries.ru"}, max_bytes=100000)
        assert created is True and repeated is False and first_id == second_id
        stored = json.loads(session.scalar(select(InternalWbObservation.response_json)))
        assert stored["authorizev3"] == "[redacted]"
        assert stored["nested"]["cookie"] == "[redacted]"


def test_supplier_cannot_be_reused_for_another_account():
    with session_factory() as session:
        session.add_all([Account(id="pobeda", name="P", token_env="P"), Account(id="z", name="Z", token_env="Z")])
        session.commit()
        pair(session, "pobeda", "same-sid")
        with pytest.raises(BridgeError, match="supplier_already_paired"):
            pair(session, "z", "same-sid")


@pytest.mark.parametrize("source,path", CATALOG_CAPTURES)
def test_matching_capture_updates_only_confirmed_observation_time(source, path, monkeypatch):
    received = datetime(2026, 12, 4, 20, tzinfo=timezone.utc)
    monkeypatch.setattr("app.internal_bridge.utcnow", lambda: received)
    host = SELLER_REVIEWS_HOST

    def put(db, cabinet, at, event_id):
        body = {"account_id": cabinet, "supplier_id": cabinet, "event_id": event_id, "observed_at": at,
                "source_key": source, "request": {"host": host, "path": path, "method": "GET"}, "response": {}}
        return ingest(db, body, allowed_hosts={host}, max_bytes=100000)

    with session_factory() as db:
        for cabinet in ("zhelezoglo", "darashina"):
            db.add(Account(id=cabinet, name=cabinet, token_env="TEST"))
            db.commit()
            pair(db, cabinet, cabinet)
        first = received.replace(hour=8)
        later = received.replace(hour=11)
        created, row_id = put(db, "zhelezoglo", first.isoformat(), "first")
        assert created
        # A first capture lacking a usable client time has a record date only.
        put(db, "darashina", None, "unknown")
        other = _source_states(db, ["darashina"])[0]
        assert other["last_observed_at"] is None and other["last_sync_at"] == received.replace(tzinfo=None).isoformat()
        for at, event_id in ((later.astimezone(timezone.utc).isoformat(), "later"),
                             (first.isoformat(), "first"), (received.replace(hour=9).isoformat(), "delayed"),
                             ("2035-01-01T10:00:00Z", "future"), ("2026-12-04T14:00:00", "naive"),
                             (None, "no-clock"), ("malformed", "bad-clock")):
            assert put(db, "zhelezoglo", at, event_id) == (False, row_id)
        records = db.scalars(select(InternalWbObservation)).all()
        assert len(records) == 2
        saved = db.get(InternalWbObservation, row_id)
        assert saved.event_id == "first" and saved.observed_at == first.replace(tzinfo=None)
        assert saved.last_observed_at == later.replace(tzinfo=None)
        assert db.scalar(select(InternalWbEndpointSchema.sample_count)) == 2
        row = _source_states(db, ["zhelezoglo"])[0]
        assert (row["observations"], row["last_sync_at"], row["last_observed_at"]) == (
            1, saved.observed_at.isoformat(), saved.last_observed_at.isoformat())
        assert _source_states(db, ["darashina"])[0] == other


def test_only_allowlisted_read_requests_are_ingested():
    with session_factory() as session:
        session.add(Account(id="pobeda", name="P", token_env="P"))
        session.commit()
        pair(session, "pobeda", "sid-pobeda")
        body = payload()
        body["request"]["method"] = "POST"
        with pytest.raises(BridgeError, match="read_only_observation_required"):
            ingest(session, body, allowed_hosts={"seller-reviews.wildberries.ru"}, max_bytes=100000)
        body["request"]["method"] = "GET"
        body["request"]["host"] = "evil.invalid"
        with pytest.raises(BridgeError, match="request_not_allowlisted"):
            ingest(session, body, allowed_hosts={"seller-reviews.wildberries.ru"}, max_bytes=100000)


def test_confirmed_passive_returns_post_is_observed_but_other_post_is_rejected():
    with session_factory() as session:
        session.add(Account(id="pobeda", name="P", token_env="P"))
        session.commit()
        pair(session, "pobeda", "sid-pobeda")
        body = payload()
        body["passive_observation"] = True
        body["source_key"] = "return_archive_internal"
        body["request"] = {
            "host": "seller.wildberries.ru",
            "path": "/ns/api/suppliers-product-checking/api/v2/claims/getClaimsObjects",
            "method": "POST",
            "safe_body": {"params": {"claimIDs": ["claim-1"]}, "token": "must-redact"},
        }
        created, _ = ingest(session, body, allowed_hosts={"seller.wildberries.ru"}, max_bytes=100000)
        assert created is True
        row = session.scalar(select(InternalWbObservation))
        assert json.loads(row.request_json)["safe_body"]["token"] == "[redacted]"
        body["request"]["path"] = "/unknown/write"
        with pytest.raises(BridgeError, match="read_only_observation_required"):
            ingest(session, body, allowed_hosts={"seller.wildberries.ru"}, max_bytes=100000)


def test_sanitizer_masks_tokens_recursively():
    result = sanitize({"token": "abc", "safe": {"wb-seller-lk": "def"}, "text": "ok"})
    assert result == {"token": "[redacted]", "safe": {"wb-seller-lk": "[redacted]"}, "text": "ok"}


def test_retention_and_manual_clear_delete_only_discovery_observations():
    from datetime import timedelta
    from app.models import Chat, utcnow
    with session_factory() as session:
        session.add(Account(id="pobeda", name="P", token_env="P"))
        session.commit()
        pair(session, "pobeda", "sid-pobeda")
        ingest(session, payload(), allowed_hosts={"seller-reviews.wildberries.ru"}, max_bytes=100000)
        row = session.scalar(select(InternalWbObservation))
        row.observed_at = utcnow() - timedelta(days=31)
        session.add(Chat(account_id="pobeda", wb_chat_id="chat-1", buyer_name="B"))
        session.commit()
        assert purge_observations(session, retention_days=30) == 1
        assert session.scalar(select(InternalWbObservation)) is None
        assert session.scalar(select(Chat)).wb_chat_id == "chat-1"
        ingest(session, payload(), allowed_hosts={"seller-reviews.wildberries.ru"}, max_bytes=100000)
        assert clear_observations(session, account_id="pobeda") == 1
        assert session.scalar(select(Chat)).wb_chat_id == "chat-1"


def test_local_bridge_endpoints_require_secret_and_pairing(monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    from sqlalchemy.orm import sessionmaker
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    with sessions() as session:
        session.add(Account(id="pobeda", name="P", token_env="P"))
        session.commit()

    def override_db():
        with sessions() as session:
            yield session

    main_module.app.dependency_overrides[main_module.get_db] = override_db
    settings = Settings(_env_file=None, active_accounts="zhelezoglo", enable_internal_wb_capture=True,
                        internal_wb_discovery=True, wb_internal_bridge_secret="bridge-secret")
    monkeypatch.setattr(main_module, "settings", settings)
    client = TestClient(main_module.app)
    try:
        assert client.post("/api/internal-wb/pair", json={"account_id": "pobeda", "supplier_id": "sid", "confirm": True}).status_code == 401
        headers = {"X-WB-Bridge-Secret": "bridge-secret", "Origin": "https://seller.wildberries.ru"}
        assert client.post("/api/internal-wb/pair", headers=headers, json={"account_id": "pobeda", "supplier_id": "sid", "confirm": False}).status_code == 409
        # Even an old enabled database row cannot bypass the active cabinet selection.
        assert client.post("/api/internal-wb/pair", headers=headers, json={"account_id": "pobeda", "supplier_id": "sid", "confirm": True}).status_code == 404
        settings.active_accounts = "pobeda"
        assert client.post("/api/internal-wb/pair", headers=headers, json={"account_id": "pobeda", "supplier_id": "sid", "confirm": True}).status_code == 200
        before_ingest = client.get("/api/accounts").json()["accounts"][0]["internal_bridge"]
        assert before_ingest["paired"] is True and before_ingest["last_seen_at"] is None
        event = payload(supplier="sid")
        assert client.post("/api/internal-wb/ingest", headers=headers, json=event).status_code == 200
        settings.active_accounts = "zhelezoglo"
        assert client.post("/api/internal-wb/ingest", headers=headers, json=event).status_code == 404
        assert client.get("/api/internal-wb/status", headers=headers).json()["accounts"][0]["supplier_id"] == "sid"
        accounts = client.get("/api/accounts").json()["accounts"]
        assert accounts[0]["internal_bridge"]["paired"] is True
        assert accounts[0]["internal_bridge"]["unknown_schema_count"] == 1
        cleared = client.delete("/api/internal-wb/observations", headers=headers).json()
        assert cleared == {"ok": True, "deleted": 1, "account_id": None, "business_data_untouched": True}
    finally:
        main_module.app.dependency_overrides.clear()


def test_discovery_ingest_is_rejected_while_discovery_is_disabled(monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    from sqlalchemy.orm import sessionmaker
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    with sessions() as session:
        session.add(Account(id="pobeda", name="P", token_env="P"))
        session.commit()
        pair(session, "pobeda", "sid")

    def override_db():
        with sessions() as session:
            yield session

    main_module.app.dependency_overrides[main_module.get_db] = override_db
    monkeypatch.setattr(main_module, "settings", Settings(_env_file=None, active_accounts="pobeda",
                        enable_internal_wb_capture=True, internal_wb_discovery=False, wb_internal_bridge_secret="bridge-secret"))
    try:
        client = TestClient(main_module.app)
        headers = {"X-WB-Bridge-Secret": "bridge-secret", "Origin": "https://seller.wildberries.ru"}
        assert client.post("/api/internal-wb/ingest", headers=headers, json=payload(supplier="sid")).status_code == 409
    finally:
        main_module.app.dependency_overrides.clear()
