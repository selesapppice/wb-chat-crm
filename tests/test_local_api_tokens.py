import os
import base64
import json
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import main as main_module
from app.database import Base
from app.models import Account, InternalWbAccountBinding, SyncState, utcnow
from app.secret_store import delete_token, load_token, save_token


def test_server_encryption_binds_ciphertext_to_account_and_key(tmp_path, monkeypatch):
    from app.config import get_settings
    from app.secret_store import _server_secret, TokenStoreError

    keyfile = tmp_path / "server.key"
    keyfile.write_bytes(os.urandom(32))
    keyfile.chmod(0o600)
    monkeypatch.setattr(get_settings(), "server_secret_key_file", str(keyfile))
    value = b"synthetic-server-credential"
    encrypted = _server_secret(value, "auth-totp-v1:1", protect=True)
    assert value not in encrypted
    assert _server_secret(encrypted, "auth-totp-v1:1", protect=False) == value
    for ciphertext, account in (
        (encrypted, "auth-totp-v1:2"),
        (encrypted[:-1] + bytes([encrypted[-1] ^ 1]), "auth-totp-v1:1"),
        (b"old-windows-data", "auth-totp-v1:1"),
    ):
        with pytest.raises(TokenStoreError):
            _server_secret(ciphertext, account, protect=False)
    keyfile.write_bytes(os.urandom(32))
    with pytest.raises(TokenStoreError):
        _server_secret(encrypted, "auth-totp-v1:1", protect=False)
    keyfile.unlink()
    with pytest.raises(TokenStoreError):
        _server_secret(encrypted, "auth-totp-v1:1", protect=False)


@pytest.mark.skipif(os.name == "nt", reason="POSIX key permissions")
def test_server_encryption_rejects_public_keyfile(tmp_path, monkeypatch):
    from app.config import get_settings
    from app.secret_store import _server_secret, TokenStoreError

    path = tmp_path / "key"
    path.write_bytes(os.urandom(32))
    path.chmod(0o644)
    monkeypatch.setattr(get_settings(), "server_secret_key_file", str(path))
    with pytest.raises(TokenStoreError, match="permissions"):
        _server_secret(b"secret", "account", protect=True)


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
def test_local_token_is_encrypted_and_recoverable_only_from_store(tmp_path):
    value = "fake-token-for-roundtrip-only"
    save_token("zhelezoglo", value, root=tmp_path)
    assert value.encode() not in (tmp_path / "zhelezoglo.dpapi").read_bytes()
    assert load_token("zhelezoglo", root=tmp_path) == value
    delete_token("zhelezoglo", root=tmp_path)
    assert load_token("zhelezoglo", root=tmp_path) is None


def test_token_endpoint_is_local_only_and_never_echoes_value(monkeypatch):
    supplier_id = "12345678-1234-4234-8234-123456789abc"
    def fake_token(sid=supplier_id, exp=None):
        payload = {"sid": sid, "exp": exp if exp is not None else int(time.time()) + 3600}
        encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        return f"header.{encoded}.signature"
    token = fake_token()
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id="zhelezoglo", name="Железогло", token_env="WB_TOKEN_ZHELEZOGLO", enabled=True))
        db.add(InternalWbAccountBinding(account_id="zhelezoglo", supplier_id=supplier_id))
        db.add(SyncState(account_id="zhelezoglo", source="catalog", status="unavailable",
                         last_sync_at=utcnow(), last_error="WB API 403",
                         cursor='{"updatedAt":"2026-12-01T10:00:00Z","nmID":42}'))
        db.commit()

    def test_db():
        with Session(engine) as db:
            yield db

    saved = []
    monkeypatch.setattr(main_module, "save_token", lambda account_id, value: saved.append((account_id, value)))
    main_module.app.dependency_overrides[main_module.get_db] = test_db
    try:
        client = TestClient(main_module.app, base_url="http://127.0.0.1:8810")
        bad = client.post(
            "/api/local-settings/api-tokens",
            json={"account_id": "zhelezoglo", "token": token},
            headers={"Origin": "https://untrusted.example"},
        )
        assert bad.status_code == 403
        assert saved == []
        good = client.post(
            "/api/local-settings/api-tokens",
            json={"account_id": "zhelezoglo", "token": token},
            headers={"Origin": "http://127.0.0.1:8810"},
        )
        assert good.status_code == 200
        assert saved == [("zhelezoglo", token)]
        assert token not in good.text
        assert good.json()["cabinet_verified"] is True
        with Session(engine) as db:
            state = db.query(SyncState).filter_by(account_id="zhelezoglo", source="catalog").one()
            assert state.status == "idle"
            assert state.last_sync_at is None and state.last_error is None
            assert json.loads(state.cursor)["nmID"] == 42
        wrong = client.post("/api/local-settings/api-tokens", json={"account_id": "zhelezoglo", "token": fake_token("87654321-1234-4234-8234-123456789abc")})
        assert wrong.status_code == 422 and wrong.json()["detail"] == "wb_token_other_cabinet"
        expired = client.post("/api/local-settings/api-tokens", json={"account_id": "zhelezoglo", "token": fake_token(exp=1)})
        assert expired.status_code == 422 and expired.json()["detail"] == "wb_token_expired"
        assert saved == [("zhelezoglo", token)]
    finally:
        main_module.app.dependency_overrides.pop(main_module.get_db, None)
        engine.dispose()
