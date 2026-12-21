"""Offline checks for the official Content API catalogue walk."""

import asyncio
import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app import case_services
from app.config import Settings
from app.database import Base
from app.models import Account, InternalWbAccountBinding, ProductSnapshot, SyncState, utcnow
from app.wb_client import WBAPIError
from app.wb_product_client import CatalogPage, WBProductClient, normalise_card, parse_catalog_page


def _database():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([
            Account(id="zhelezoglo", name="Железогло", token_env="Z", enabled=True),
            Account(id="darashina", name="Дарашина", token_env="D", enabled=True),
        ])
        db.flush()
        db.add_all([
            InternalWbAccountBinding(account_id="zhelezoglo", supplier_id="seller-z"),
            InternalWbAccountBinding(account_id="darashina", supplier_id="seller-d"),
            ProductSnapshot(account_id="zhelezoglo", nm_id="1", price_json='{"price": 99}'),
            ProductSnapshot(account_id="darashina", nm_id="1", card_json='{"title":"other"}'),
        ])
        db.commit()
    return engine


def test_catalog_page_requires_complete_cursor_and_valid_rows():
    page = parse_catalog_page({"cards": [{"nmID": 42}],
                               "cursor": {"updatedAt": "2026-12-01T10:00:00Z", "nmID": 42, "total": 1}}, 100)
    assert page.nm_id == 42
    assert page.total == 1
    with pytest.raises(WBAPIError):
        parse_catalog_page({"cards": [{"nmID": 42}], "cursor": {"total": 1}}, 100)
    with pytest.raises(WBAPIError):
        parse_catalog_page({"cards": [{"nmID": "42"}],
                            "cursor": {"updatedAt": "date", "nmID": 42, "total": 1}}, 100)


def test_catalog_sync_checkpoints_pages_per_account_and_waits_24_hours(monkeypatch):
    engine = _database()
    with Session(engine) as db:
        existing = db.scalar(select(ProductSnapshot).where(ProductSnapshot.account_id == "zhelezoglo",
                                                            ProductSnapshot.nm_id == "1"))
        existing.card_json = json.dumps(normalise_card({"cards": [{"nmID": 1, "title": "Product 1"}]}, 1),
                                        ensure_ascii=False)
        existing.refreshed_at = utcnow() - timedelta(days=2)
        db.commit()
        old_refresh = db.scalar(select(ProductSnapshot).where(ProductSnapshot.account_id == "zhelezoglo",
                                                              ProductSnapshot.nm_id == "1")).refreshed_at
    pages = [
        CatalogPage(tuple({"nmID": n, "title": f"Product {n}"} for n in range(1, 101)),
                    "2026-12-01T10:00:00Z", 100, 100),
        CatalogPage(({"nmID": 101, "title": "Product 101"},), "2026-12-01T11:00:00Z", 101, 1),
        CatalogPage((), None, None, 0),
    ]
    calls = []

    class FakeClient:
        def __init__(self, _token, _content, _prices, *, account_id):
            assert account_id == "zhelezoglo"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def get_cards_page(self, cursor):
            calls.append(cursor)
            return pages.pop(0)

    monkeypatch.setattr(case_services, "WBProductClient", FakeClient)
    monkeypatch.setattr(case_services, "check_account_binding", lambda _token, _sid: True)
    settings = Settings(_env_file=None, app_mode="live")
    with Session(engine) as db:
        first = asyncio.run(case_services.sync_catalog_cache(db, settings, "zhelezoglo", "fake-token"))
        state = db.scalar(select(SyncState).where(SyncState.account_id == "zhelezoglo", SyncState.source == "catalog"))
        assert first == {"catalog": 100, "changed": True, "complete": False}
        assert state.status == "running"
        assert json.loads(state.cursor) == {"updatedAt": "2026-12-01T10:00:00Z", "nmID": 100}
        assert db.scalar(select(ProductSnapshot).where(ProductSnapshot.account_id == "zhelezoglo",
                                                       ProductSnapshot.nm_id == "1")).refreshed_at == old_refresh
    with Session(engine) as db:
        second = asyncio.run(case_services.sync_catalog_cache(db, settings, "zhelezoglo", "fake-token"))
        assert second == {"catalog": 1, "changed": True, "complete": True}
        assert asyncio.run(case_services.sync_catalog_cache(db, settings, "zhelezoglo", "fake-token"))["skipped"] == "fresh"
        assert calls == [None, ("2026-12-01T10:00:00Z", 100)]
        assert db.scalar(select(ProductSnapshot).where(ProductSnapshot.account_id == "zhelezoglo",
                                                       ProductSnapshot.nm_id == "1")).price_json == '{"price": 99}'
        assert db.scalar(select(ProductSnapshot).where(ProductSnapshot.account_id == "darashina",
                                                       ProductSnapshot.nm_id == "1")).card_json == '{"title":"other"}'
        assert db.scalar(select(ProductSnapshot).where(ProductSnapshot.account_id == "zhelezoglo",
                                                       ProductSnapshot.nm_id == "101")) is not None
        state = db.scalar(select(SyncState).where(SyncState.account_id == "zhelezoglo", SyncState.source == "catalog"))
        state.last_sync_at = utcnow() - timedelta(days=2)
        db.commit()
        result = asyncio.run(case_services.sync_catalog_cache(db, settings, "zhelezoglo", "fake-token"))
        assert result == {"catalog": 0, "changed": False, "complete": True}
        assert calls[-1] == ("2026-12-01T11:00:00Z", 101)
        assert json.loads(state.cursor)["nmID"] == 101
    engine.dispose()


def test_catalog_403_keeps_cursor_and_backs_off(monkeypatch):
    engine = _database()
    calls = []

    class ForbiddenClient:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def get_cards_page(self, cursor):
            calls.append(cursor)
            raise WBAPIError("Каталог товаров: WB API 403 token=fake-token")

    monkeypatch.setattr(case_services, "WBProductClient", ForbiddenClient)
    monkeypatch.setattr(case_services, "check_account_binding", lambda _token, _sid: True)
    with Session(engine) as db:
        settings = Settings(_env_file=None, app_mode="live")
        first = asyncio.run(case_services.sync_catalog_cache(db, settings, "zhelezoglo", "fake-token"))
        second = asyncio.run(case_services.sync_catalog_cache(db, settings, "zhelezoglo", "fake-token"))
        state = db.scalar(select(SyncState).where(SyncState.account_id == "zhelezoglo", SyncState.source == "catalog"))
        assert "403" in first["error"]
        assert second["skipped"] == "fresh"
        assert state.status == "unavailable"
        assert state.cursor is None
        assert "fake-token" not in state.last_error
        assert calls == [None]
    engine.dispose()


def test_catalog_repeated_cursor_does_not_checkpoint_or_save_rows(monkeypatch):
    engine = _database()

    class RepeatedClient:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def get_cards_page(self, cursor):
            assert cursor == ("2026-12-01T10:00:00Z", 100)
            return CatalogPage(({"nmID": 999, "title": "Should not save"},), cursor[0], cursor[1], 1)

    monkeypatch.setattr(case_services, "WBProductClient", RepeatedClient)
    monkeypatch.setattr(case_services, "check_account_binding", lambda _token, _sid: True)
    with Session(engine) as db:
        db.add(SyncState(account_id="zhelezoglo", source="catalog", status="running",
                         cursor='{"updatedAt":"2026-12-01T10:00:00Z","nmID":100}'))
        db.commit()
        result = asyncio.run(case_services.sync_catalog_cache(
            db, Settings(_env_file=None, app_mode="live"), "zhelezoglo", "fake-token"))
        assert result["error"] == "catalog_cursor_repeated"
        assert db.scalar(select(ProductSnapshot).where(ProductSnapshot.account_id == "zhelezoglo",
                                                       ProductSnapshot.nm_id == "999")) is None
        state = db.scalar(select(SyncState).where(SyncState.account_id == "zhelezoglo", SyncState.source == "catalog"))
        assert json.loads(state.cursor)["nmID"] == 100
    engine.dispose()


def test_catalog_duplicate_article_on_one_page_is_upserted_once(monkeypatch):
    engine = _database()

    class DuplicateClient:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def get_cards_page(self, _cursor):
            return CatalogPage(({"nmID": 999, "title": "First"},
                                {"nmID": 999, "title": "Updated"}),
                               "2026-12-01T10:00:00Z", 999, 2)

    monkeypatch.setattr(case_services, "WBProductClient", DuplicateClient)
    monkeypatch.setattr(case_services, "check_account_binding", lambda _token, _sid: True)
    with Session(engine) as db:
        result = asyncio.run(case_services.sync_catalog_cache(
            db, Settings(_env_file=None, app_mode="live"), "zhelezoglo", "fake-token"))
        assert result["complete"] is True
        rows = db.scalars(select(ProductSnapshot).where(ProductSnapshot.account_id == "zhelezoglo",
                                                        ProductSnapshot.nm_id == "999")).all()
        assert len(rows) == 1
        assert json.loads(rows[0].card_json)["title"] == "Updated"
    engine.dispose()


def test_catalog_http_request_uses_full_export_filter_and_safe_429_backoff(monkeypatch):
    url = "https://content-api.wildberries.ru/content/v2/get/cards/list"
    requests = []
    waits = []

    class FakeHttpClient:
        async def request(self, method, request_url, **kwargs):
            requests.append((method, request_url, kwargs))
            response_request = httpx.Request(method, request_url)
            if len(requests) == 1:
                return httpx.Response(429, headers={"Retry-After": "2"}, request=response_request)
            return httpx.Response(200, json={"cards": [], "cursor": {"total": 0}}, request=response_request)

    async def fake_sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr("app.wb_product_client.asyncio.sleep", fake_sleep)
    client = WBProductClient("dummy", "https://content-api.wildberries.ru",
                             "https://discounts-prices-api.wildberries.ru", account_id="catalog-test")
    client._client = FakeHttpClient()
    page = asyncio.run(client.get_cards_page(("2026-12-01T10:00:00Z", 42)))
    assert page.total == 0
    assert [request[1] for request in requests] == [url, url]
    body = requests[0][2]["json"]["settings"]
    assert body == {"sort": {"ascending": True}, "filter": {"withPhoto": -1},
                    "cursor": {"limit": 100, "updatedAt": "2026-12-01T10:00:00Z", "nmID": 42}}
    assert any(wait >= 2 for wait in waits)
    assert any(0.7 <= wait <= 0.9 for wait in waits)


def test_catalog_http_error_does_not_include_response_body(monkeypatch):
    class FakeHttpClient:
        async def request(self, method, request_url, **_kwargs):
            return httpx.Response(403, text="private WB response payload",
                                  request=httpx.Request(method, request_url))

    client = WBProductClient("dummy", "https://content-api.wildberries.ru",
                             "https://discounts-prices-api.wildberries.ru", account_id="catalog-denied")
    client._client = FakeHttpClient()
    with pytest.raises(WBAPIError) as error:
        asyncio.run(client.get_cards_page())
    assert "WB API 403" in str(error.value)
    assert "private WB response payload" not in str(error.value)
