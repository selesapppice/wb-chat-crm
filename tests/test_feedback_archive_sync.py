import asyncio
from datetime import timedelta
import pytest
from sqlalchemy import create_engine,select,func
from sqlalchemy.orm import Session
from app.database import Base
from app.models import Account,ReviewSnapshot,SyncState,utcnow
from app.feedback_archive import sync_archive_page,read_cursor


@pytest.fixture
def db():
    engine=create_engine('sqlite://')
    Base.metadata.create_all(engine)
    with Session(engine,expire_on_commit=False) as session:
        session.add(Account(id='a',name='A',token_env='TEST'))
        session.commit()
        yield session
    engine.dispose()


def rows(*ids):
    return [{'id':key,'text':key,'productValuation':4} for key in ids]


def test_pages_overlap_resume_and_do_not_duplicate(db):
    now=utcnow()
    offsets=[]
    async def fetch(take,skip):
        offsets.append(skip)
        return rows('a','b','c') if skip==0 else rows('c','d')
    one=asyncio.run(sync_archive_page(db,'a',fetch,now=now,take=3))
    assert one['partial'] and not one['traversed']
    assert asyncio.run(sync_archive_page(db,'a',fetch,now=now,take=3))['skipped']
    two=asyncio.run(sync_archive_page(db,'a',fetch,now=now+timedelta(minutes=6),take=3))
    assert two['traversed'] and offsets==[0,2]
    assert db.scalar(select(func.count()).select_from(ReviewSnapshot))==4
    assert asyncio.run(sync_archive_page(db,'a',fetch,now=now+timedelta(hours=1),take=3))['skipped']


@pytest.mark.parametrize('bad',[('x','d'),('a','b','c'),()])
def test_shift_repeat_or_missing_boundary_never_claim_complete(db,bad):
    now=utcnow()
    async def first(**kwargs): return rows('a','b','c')
    asyncio.run(sync_archive_page(db,'a',first,now=now,take=3))
    async def next_page(**kwargs): return rows(*bad)
    result=asyncio.run(sync_archive_page(db,'a',next_page,now=now+timedelta(minutes=6),take=3))
    assert result['restart'] and result['partial'] and not result['changed']
    state=db.scalar(select(SyncState))
    assert read_cursor(state.cursor)['offset']==0 and state.status=='partial'
    assert db.scalar(select(func.count()).select_from(ReviewSnapshot))==3


def test_commit_failure_rolls_back_page_and_offset(db,monkeypatch):
    commit=db.commit
    count=0
    def broken():
        nonlocal count
        count+=1
        if count==2: raise RuntimeError('private database details')
        return commit()
    monkeypatch.setattr(db,'commit',broken)
    async def fetch(**kwargs): return rows('a','b')
    result=asyncio.run(sync_archive_page(db,'a',fetch))
    assert not result['changed'] and result['error']=='RuntimeError'
    assert db.scalar(select(func.count()).select_from(ReviewSnapshot))==0
    assert db.scalar(select(SyncState)).cursor is None


def test_concurrent_worker_does_not_read_another_page(db):
    now=utcnow()
    async def forbidden(**kwargs): pytest.fail('Duplicate fetch')
    async def fetch(**kwargs):
        with Session(db.get_bind()) as second:
            assert (await sync_archive_page(second,'a',forbidden,now=now))['skipped']
        return []
    assert asyncio.run(sync_archive_page(db,'a',fetch,now=now))['traversed']


@pytest.mark.parametrize("blocked", [False, True])
def test_worker_shared_pause_and_basic_slot(db, monkeypatch, blocked):
    from types import SimpleNamespace
    from app import wb_case_client, communication_quota
    from app.feedback_archive import sync_feedback_archive
    from app.models import CommunicationListSlot
    calls = []
    class Client:
        def __init__(self, *args): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def list_archived_feedback_page(self, **params):
            calls.append(params)
            return rows('old')
    monkeypatch.setattr(wb_case_client, 'WBCaseClient', Client)
    monkeypatch.setattr(communication_quota, 'basic_wb_token', lambda token: True)
    if blocked:
        db.add(SyncState(account_id='a', source='questions', status='error',
                         last_sync_at=utcnow(), last_error='HTTP 429'))
        db.commit()
    settings=SimpleNamespace(demo_mode=False,active_account_ids=['a'],
        wb_feedbacks_api_base_url='unused',wb_marketplace_api_base_url='unused')
    result=asyncio.run(sync_feedback_archive(db,settings,'a','fake'))
    assert len(calls)==(0 if blocked else 1)
    if blocked:
        assert result['skipped'] and db.get(CommunicationListSlot,'a') is None
    else:
        assert result['traversed'] and db.get(CommunicationListSlot,'a').last_source=='feedback_archive'
        assert communication_quota.list_wait(db,'a','feedbacks','fake')


def test_large_archive_meets_saved_boundary_after_resume(db, monkeypatch):
    from app import feedback_archive
    monkeypatch.setattr(feedback_archive, "ARCHIVE_WINDOW", 6)
    now = utcnow()
    ids = list("abcdefghi")
    calls = []

    async def fetch(take, skip, order="dateDesc"):
        calls.append((order, skip))
        assert skip + take <= 6
        ordered = ids if order == "dateDesc" else ids[::-1]
        return rows(*ordered[skip:skip+take])

    for turn in range(4):
        result = asyncio.run(sync_archive_page(db, "a", fetch, take=3, now=now+timedelta(minutes=6*turn)))
        assert result["traversed"] == (turn == 3)
        if turn == 1:
            ids.insert(0, "new")

    assert calls == [("dateDesc", 0), ("dateDesc", 2), ("dateAsc", 0), ("dateAsc", 2)]
    assert set(db.scalars(select(ReviewSnapshot.feedback_id))) == set("abcdefghi")
    assert result["records"] == 1
    assert "until" not in read_cursor(db.scalar(select(SyncState)).cursor)


def test_archive_retries_old_checkpoint_in_ascending_order(db):
    import json
    from app.feedback_archive import _digest
    now = utcnow()
    checkpoint = {**read_cursor(None), "offset": 199600, "edge": _digest("saved")}
    db.add(SyncState(account_id="a", source="feedback_archive", status="error",
                     last_sync_at=now-timedelta(hours=4), last_error="WBCaseHTTPError HTTP 400",
                     cursor=json.dumps(checkpoint)))
    db.commit()

    async def fetch(**params):
        assert params == {"take": 500, "skip": 0, "order": "dateAsc"}
        return rows("old", "saved", "already-seen")

    result = asyncio.run(sync_archive_page(db, "a", fetch, take=500, now=now))
    assert result["traversed"]
    assert list(db.scalars(select(ReviewSnapshot.feedback_id))) == ["old"]


def test_archive_never_reports_uncovered_gap_as_complete(db, monkeypatch):
    from app import feedback_archive
    monkeypatch.setattr(feedback_archive, "ARCHIVE_WINDOW", 3)
    now = utcnow()

    async def fetch(take, skip, order="dateDesc"):
        return rows(*("abc" if order == "dateDesc" else "ihg"))

    result = asyncio.run(sync_archive_page(db, "a", fetch, take=3, page_budget=4, now=now))
    state = db.scalar(select(SyncState))
    assert result["partial"] and state.status == "error"
    assert not read_cursor(state.cursor)["done"]
