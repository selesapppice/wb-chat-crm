import asyncio

import pytest

from app.wb_case_client import WBCaseClient
from app.wb_client import WBAPIError


def read_pages(responder, archived=False):
    client = WBCaseClient("test", "https://feedbacks.invalid", "https://marketplace.invalid")
    calls = []

    async def request(method, url, label, *, retry, params):
        assert method == "GET" and url.endswith("/api/v1/claims") and retry is False
        assert params["limit"] == 200 and params["is_archive"] == str(archived).lower()
        calls.append(params["offset"])
        return responder(params["offset"])

    client._request = request
    return asyncio.run(client.list_return_claims(is_archive=archived)), calls


def test_over_one_thousand_and_short_pages_with_total():
    items = [{"id": str(i)} for i in range(1207)]
    rows, calls = read_pages(lambda offset: {"claims": items[offset:offset + 187], "total": len(items)}, True)
    assert rows == items
    assert calls == list(range(0, 1207, 187))


def test_absent_total_reads_to_empty_and_deduplicates_an_overlap():
    pages = {0: [{"id": "a"}, {"id": "b"}], 2: [{"id": "b"}, {"id": "c"}], 4: []}
    rows, calls = read_pages(lambda offset: {"claims": pages[offset]})
    assert [r["id"] for r in rows] == ["a", "b", "c"]
    assert calls == [0, 2, 4]


@pytest.mark.parametrize("later", [
    {"claims": [], "total": 3},
    {"claims": [{"id": "a"}], "total": 3},
    {"claims": [{"id": "c"}], "total": 4},
    {"claims": [{"broken": True}], "total": 3},
    {"data": {}},
])
def test_interrupted_inconsistent_or_repeated_page_cannot_report_success(later):
    first = {"claims": [{"id": "a"}, {"id": "b"}], "total": 3}
    with pytest.raises(WBAPIError, match="не полностью"):
        read_pages(lambda offset: first if offset == 0 else later)

def test_basic_token_resumes_one_page_per_hour_across_sessions(tmp_path, monkeypatch):
    import base64
    from datetime import timedelta
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app import case_services
    from app.config import Settings
    from app.database import Base
    from app.models import Account, ReturnScanProgress, ReturnSnapshot, SyncState, utcnow

    clock = [utcnow()]
    monkeypatch.setattr(case_services, "utcnow", lambda: clock[0])
    token = "test." + base64.urlsafe_b64encode(b'{"acc":1}').decode() + ".test"
    settings = Settings(_env_file=None, app_mode="live")
    engine = create_engine(f"sqlite:///{tmp_path / 'scan.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Account(id="zhelezoglo", name="Test", token_env="TEST"))
        db.commit()

    pages = {(False, 0): ([{"id": "a", "status": 0}], 2), (False, 1): ([{"id": "b", "status": 0}], 2),
             (True, 0): ([{"id": "a", "status": 2}], 1)}
    calls = []

    class Client:
        def __init__(self, *args):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return None
        async def return_claim_page(self, *, is_archive, offset):
            calls.append((is_archive, offset))
            return pages[is_archive, offset]

    monkeypatch.setattr(case_services, "WBCaseClient", Client)
    def sync():
        with Session(engine) as db:
            return asyncio.run(case_services.sync_return_cache(db, settings, "zhelezoglo", token))

    assert sync()["partial"] and sync()["skipped"]
    with Session(engine) as db:
        assert db.query(SyncState).one().last_success_at is None
        assert db.query(ReturnSnapshot).count() == 1
        assert db.query(ReturnScanProgress).count() == 1
    clock[0] += timedelta(minutes=61)
    assert sync()["partial"]
    clock[0] += timedelta(minutes=61)
    assert sync()["returns"] == 2
    assert calls == [(False, 0), (False, 1), (True, 0)]
    with Session(engine) as db:
        assert db.query(SyncState).one().status == "success"
        assert db.query(ReturnSnapshot).count() == 2
        assert db.query(ReturnScanProgress).count() == 0
    engine.dispose()
