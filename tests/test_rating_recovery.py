import asyncio
import json
from datetime import datetime, timedelta, timezone
import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from fastapi import HTTPException

from app.config import Settings
from app.database import Base
from app.models import Account, ItemRatingSnapshot, OfficialOrderFeedSnapshot, SyncState
from app.official_analytics import sync_item_rating, sync_order_feed, RATING_SOURCE, FEED_SOURCE, AnalyticsError
from app.source_status import source_panel
from app.workspace_modules import workspace_ratings

ACCOUNT = "zhelezoglo"
CONFIG = Settings(_env_file=None, app_mode="live", active_accounts=ACCOUNT, wb_token_zhelezoglo="fixture")
SECRET = "private" * 100


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, autoflush=False, expire_on_commit=False) as session:
        session.add(Account(id=ACCOUNT, name="Тест", token_env="TEST_ONLY", enabled=True))
        session.commit()
        yield session
    engine.dispose()


class Page:
    def __init__(self, response):
        self.response = response
        self.body = None

    async def post(self, path, body):
        self.body = body
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def read(db, payload, *, feed=False, token=SECRET):
    client = Page(payload)
    fn = sync_order_feed if feed else sync_item_rating
    return asyncio.run(fn(db, CONFIG, ACCOUNT, token, client=client)), client.body


def ready(db, source=RATING_SOURCE, minutes=200):
    state = db.query(SyncState).filter_by(source=source).one()
    state.last_sync_at = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    db.commit()
    return state


def rating(n):
    return {"nmId": n, "title": f"Светильник №{n}", "feedbackRating": {"current": 4.5},
            "feedbackCount": {"current": 2}, "fiveStar": {"current": 1},
            "fourStar": {"current": 1}, "oneStar": {"current": 0}}


@pytest.mark.parametrize("exc,part", [(httpx.ReadTimeout(""),"ожидания"),
    (httpx.ConnectError(SECRET),"сети"), (RuntimeError(SECRET),"обработать"),
    (httpx.ProxyError(SECRET),"прокси"), (json.JSONDecodeError("bad",SECRET,0),"формат")])
def test_error_recovery(db, exc, part):
    data = {"items": [rating(1), rating(1)]}
    assert read(db, data)[0] == {"items": 1, "partial": False, "changed": True}
    state = ready(db)
    first = state.last_change_at
    success = state.last_success_at
    error = read(db, exc)[0]["error"]
    assert part in error and SECRET[:10] not in error
    assert state.last_error == error and state.last_success_at == success
    assert state.status == "error" and state.last_result_count == 1
    assert read(db, data)[1] is None
    assert workspace_ratings(db, ACCOUNT)["items"][0]["feedback_rating"] == 4.5
    ready(db)
    assert not read(db, data)[0]["changed"]
    assert state.last_change_at == first and not state.last_error and state.status == "success"


def test_legacy_failure_and_paging_search(db):
    read(db, {"items": [rating(i) for i in range(1, 297)]})
    state = ready(db)
    state.status, state.last_error = "error", ""
    db.add(Account(id="disabled", name="Отключён", token_env="TEST", enabled=False))
    db.add(ItemRatingSnapshot(account_id="disabled", nm_id="500", title="Светильник",
                              period_start="2025-12-05", period_end="2026-12-04"))
    db.commit()
    panel = source_panel(db, CONFIG, manager=True)["accounts"][0]["sources"]
    assert "не записана" in next(x for x in panel if x["id"] == RATING_SOURCE)["last_error"]
    pages = [workspace_ratings(db, "all", q="СВЕТИЛЬНИК", offset=i) for i in range(0,296,25)]
    assert len({r["nm_id"] for page in pages for r in page["items"]}) == 296
    assert pages[0]["sources"][0]["count"] == pages[0]["total"] == 296
    assert pages[0]["sources"][0]["status"] == "error"
    assert pages[0]["sources"][0]["last_success_at"].endswith("+00:00")
    assert len(pages[-1]["items"]) == 21
    assert workspace_ratings(db, ACCOUNT, "296")["items"][0]["stars"] == [0, None, None, 1, 1]
    assert workspace_ratings(db, ACCOUNT, "%")["total"] == 0
    with pytest.raises(HTTPException):
        workspace_ratings(db, "disabled")


def test_rating_resume_atomic_and_repeated_page(db):
    data = {"items": [rating(i) for i in range(1,1000)] + [rating(1)]}
    result, body = read(db, data)
    assert result["partial"] and result["items"] == 999
    state = ready(db)
    first = state.cursor
    assert state.last_success_at is None
    assert read(db, httpx.ReadTimeout(""))[0]["error"]
    assert state.cursor == first
    ready(db)
    assert "повторил" in read(db, data)[0]["error"]
    ready(db)
    assert read(db, {"items": [rating(1001), dict(rating(1002), feedbackRating={"current": 7})]})[0]["error"]
    assert db.query(ItemRatingSnapshot).count() == 999
    ready(db)
    done, next_body = read(db, {"items": [rating(1001)]})
    assert next_body["offset"] == 1000 and next_body["currentPeriod"] == body["currentPeriod"]
    assert not done["partial"] and not state.cursor and state.last_success_at
    assert db.query(ItemRatingSnapshot).count() == 1000


def test_order_duplicate_latest_and_old_replay(db):
    older = {"srid":"one", "updatedAt":"2026-12-01T09:00:00Z", "status":"buyout"}
    newer = dict(older, updatedAt="2026-12-01T12:01:00+03:00", status="return")
    result, _ = read(db, {"orders":[newer, older, newer]}, feed=True)
    assert result["items"] == 1 and result["changed"]
    ready(db, FEED_SOURCE)
    assert not read(db, {"orders":[older]}, feed=True)[0]["changed"]
    assert db.query(OfficialOrderFeedSnapshot).one().status == "return"
    ready(db, FEED_SOURCE)
    assert read(db, {"orders":[newer, dict(newer,status="buyout")]}, feed=True)[0]["error"]
    assert db.query(OfficialOrderFeedSnapshot).one().status == "return"


def test_feed_basic_and_rate_limit(db):
    token = "a.eyJhY2MiOjF9.b"
    snapshot = "2026-12-04T04:00:00Z"
    data = {"snapshotTime":snapshot,"orders":[{"srid":"a"}]*1000}
    assert read(db, data, feed=True, token=token)[0]["partial"]
    state = ready(db, FEED_SOURCE, 2)
    assert read(db, data, feed=True, token=token)[1] is None
    ready(db, FEED_SOURCE)
    result, body = read(db, AnalyticsError("WB API 429"), feed=True)
    assert body["pagination"]["snapshotTime"] == snapshot and "429" in result["error"]
    ready(db, FEED_SOURCE, 70)
    assert read(db, data, feed=True)[1] is None
    assert state.cursor is not None
