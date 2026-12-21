"""Synthetic Marketplace pages. No transport or user database is opened."""

import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app import case_services as cases
from app.config import Settings
from app.database import Base
from app.models import Account, OrderSnapshot, SyncState, utcnow
from app.wb_case_client import WBCaseClient, WBCaseHTTPError


class Pages(WBCaseClient):
    def __init__(self):
        super().__init__("dummy", "https://fake.invalid", "https://fake.invalid", "https://returns.invalid")
        self.pages = {}
        self.reads = []
        self.batches = []
        self.statuses = {}

    async def __aenter__(self):
        return self

    async def _request(self, method, url, label, *, retry, **kwargs):
        assert retry is False
        if method == "GET":
            cursor = kwargs["params"]["next"]
            self.reads.append(cursor)
            page = self.pages[cursor]
            if isinstance(page, Exception):
                raise page
            return page
        assert method == "POST" and url.endswith("/api/v3/orders/status")
        batch = kwargs["json"]["orders"]
        assert 0 < len(batch) <= 1000
        self.batches.append(batch)
        return {"orders": [self.statuses[oid] for oid in batch if oid in self.statuses]}


@pytest.fixture
def store(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    client = Pages()
    monkeypatch.setattr(cases, "WBCaseClient", lambda *_: client)
    try:
        with Session(engine, expire_on_commit=False, autoflush=False) as db:
            db.add_all([Account(id=key, name=key, token_env="UNUSED") for key in ("pilot", "other")])
            db.commit()
            yield db, client
    finally:
        engine.dispose()


def snapshot(rid, **kw):
    return OrderSnapshot(account_id=kw.pop("account_id", "pilot"), rid=rid, nm_id="12", **kw)


def run(db):
    state = db.scalar(select(SyncState).where(SyncState.source == "orders"))
    if state:
        state.last_sync_at = utcnow() - timedelta(hours=4)
    db.commit()
    return asyncio.run(cases.sync_order_cache(db, Settings(_env_file=None), "pilot", "dummy"))


def test_scope_before_batching_status_reads(store):
    db, client = store
    rows = [{"id": i, "rid": f"item-{i}", "nmId": 12} for i in range(1, 1002)]
    db.add_all([snapshot(item["rid"]) for item in rows])
    db.add(snapshot("unrelated", account_id="other"))
    client.pages = {0: {"orders": [{"id": 2000, "rid": "unrelated"}, *rows[:999]], "next": 15},
                    15: {"orders": rows[999:], "next": 0}}
    client.statuses = {row["id"]: {"id": row["id"], "wbStatus": "sold"} for row in rows}
    assert run(db) == {"orders": 1001, "changed": True, "partial": False}
    assert client.batches == [list(range(1, 1001)), [1001]]
    assert db.scalar(select(OrderSnapshot).where(OrderSnapshot.account_id == "other")).order_id is None
    assert db.scalar(select(OrderSnapshot).where(OrderSnapshot.rid == "item-1001")).status == "sold"


def test_conflicting_article_rid_order_id_or_binding_not_sent_for_status(store):
    db, client = store
    db.add_all([snapshot("A"), snapshot("B"), snapshot("C", order_id="35"), snapshot("D"),
                snapshot("E"), snapshot("F"), snapshot("G"), snapshot("H")])
    client.pages = {0: {"orders": [
        {"id": 1, "rid": "A", "nmId": 13}, {"id": 2, "rid": "B", "srid": "other"},
        {"id": 3, "rid": "C"}, {"id": 4, "rid": "D"}, {"id": 4, "rid": "external"},
        {"id": 5, "rid": "E"}, {"id": 6, "rid": "E"}, {"id": 7, "rid": "F", "orderId": 99},
        {"id": 35, "rid": "G"}, {"id": 8, "rid": "H"}, {"id": 8, "rid": "H"},
    ]}}
    client.statuses = {8: {"id": 8, "wbStatus": "sold"}}
    assert run(db) == {"orders": 1, "changed": True, "partial": True}
    assert client.batches == [[8]]
    assert db.scalar(select(OrderSnapshot).where(OrderSnapshot.rid == "C")).order_id == "35"


def test_missing_status_retains_only_confirmed_previous_data_and_detects_delivery_changes(store):
    db, client = store
    order = snapshot("A")
    db.add(order)
    item = {"id": 1, "rid": "A", "nmId": 12, "createdAt": "2026-10-12T12:30:00Z"}
    client.pages = {0: {"orders": [item]}}
    client.statuses[1] = {"id": 1, "supplierStatus": "complete", "wbStatus": "waiting"}
    assert run(db)["changed"]
    assert not run(db)["changed"]
    client.statuses[1]["wbStatus"] = "sold"
    assert run(db)["changed"]
    client.statuses[1]["deliveredAt"] = "2026-10-14T15:00:00Z"
    assert run(db)["changed"]
    client.statuses.clear()
    assert run(db) == {"orders": 1, "changed": False, "partial": True}
    saved = json.loads(order.raw_json)["status"]
    assert saved["wbStatus"] == "sold" and saved["deliveredAt"] == "2026-10-14T15:00:00Z"
    client.statuses[1] = {"id": 1, "rid": "elsewhere", "wbStatus": "incorrect"}
    assert run(db) == {"orders": 1, "changed": False, "partial": True}
    client.statuses.clear()
    item["createdAt"] = "2026-10-12T12:29:00Z"
    assert run(db)["changed"]
    order.raw_json = json.dumps({"order": item, "status": {"id": 999, "wbStatus": "other"}})
    assert run(db)["changed"]
    assert not json.loads(order.raw_json)["status"] and order.status is None


def test_order_cursor_survives_interruption_until_end(store):
    db, client = store
    db.add(snapshot("target"))
    client.pages = {i: {"orders": [{"id": i+1, "rid": f"external-{i}"}], "next": i+1} for i in range(8)}
    assert run(db)["partial"] and not client.batches
    state = db.scalar(select(SyncState).where(SyncState.source == "orders"))
    assert state.last_success_at is None and json.loads(state.cursor) == {"next": 8}
    client.pages[8] = WBCaseHTTPError(429, "WB API 429")
    assert "429" in run(db)["error"]
    assert state.status == "error" and json.loads(state.cursor) == {"next": 8}
    client.pages[8] = {"orders": [{"id": 9, "rid": "target"}], "next": 0}
    client.statuses[9] = {"id": 9, "wbStatus": "sold"}
    assert run(db) == {"orders": 1, "changed": True, "partial": False}
    assert state.status == "success" and state.cursor is None and state.last_success_at is not None
    assert client.reads == [*range(8), 8, 8]


@pytest.mark.parametrize("page", [
    {"orders": [{"id": 1, "rid": "target"}], "next": 9},
    {"orders": [{"id": 2, "rid": "another"}], "next": 8},
    {"orders": [], "next": 12}, {"orders": [], "next": "bad"}, {"orders": "oops"}, {},
])
def test_broken_pagination_not_recorded_as_complete(store, page):
    db, client = store
    db.add(snapshot("target"))
    client.pages = {0: {"orders": [{"id": 1, "rid": "target"}], "next": 8}, 8: page}
    assert run(db)["error"] and not client.batches
    assert db.scalar(select(OrderSnapshot)).order_id is None
    state = db.scalar(select(SyncState))
    assert state.status == "error" and state.last_success_at is None
