import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.request_guard import require_own_page
from app import main as main_module


def request(host, *, scheme="https", origin=None, client="203.0.113.9"):
    headers = [(b"host", host.encode())]
    if origin:
        headers.append((b"origin", origin.encode()))
    return Request({"type": "http", "scheme": scheme, "method": "POST", "path": "/",
                    "query_string": b"", "headers": headers, "client": (client, 1234),
                    "server": (host, 443)})


def test_server_origin_does_not_open_local_tools(monkeypatch):
    monkeypatch.setattr(get_settings(), "public_origin", "https://crm.example.test")
    require_own_page(request("crm.example.test", origin="https://crm.example.test:443"))
    for req, kwargs in [
        (request("crm.example.test", scheme="http"), {}),
        (request("other.example.test"), {}),
        (request("crm.example.test", origin="https://other.example.test"), {}),
        (request("crm.example.test"), {"allow_public": False}),
        (request("127.0.0.1", scheme="http"), {}),
    ]:
        with pytest.raises(HTTPException) as err:
            require_own_page(req, **kwargs)
        assert err.value.status_code == 403
    require_own_page(request("127.0.0.1", scheme="http", client="127.0.0.1"))


def test_https_login_requires_explicit_configuration(monkeypatch):
    def database():
        with main_module.auth_session_factory() as db:
            yield db

    monkeypatch.setitem(main_module.app.dependency_overrides, main_module.get_db, database)
    monkeypatch.setattr(get_settings(), "public_origin", "")
    client = TestClient(main_module.app, base_url="https://crm.example.test")
    assert client.get("/api/auth/status").status_code == 403
    monkeypatch.setattr(get_settings(), "public_origin", "https://crm.example.test")
    assert client.get("/api/auth/status").status_code == 200
    assert client.get("/api/auth/status", headers={"origin": "https://evil.test"}).status_code == 403


@pytest.mark.parametrize("origin", ["http://crm.test", "https://u:p@crm.test",
                                  "https://crm.test/path", "https://crm.test?x=1"])
def test_invalid_server_origin_fails_closed(origin):
    with pytest.raises(ValueError):
        Settings(public_origin=origin)
