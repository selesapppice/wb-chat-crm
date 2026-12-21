"""Archive list traversal is complete for returned IDs, atomic and read-only."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import pytest
from sqlalchemy import select
from tests.test_seller_full_product import sessions
from app.models import ReturnSnapshot, SyncState
from app.seller_claim_archive import (INDEX_URL,OBJECTS_URL,SOURCE,claim_ids,claim_objects,
                                     collect_archive,sync_claim_archive,archive_source_health)


class Response:
    def __init__(self,data,status=200): self.data,self.status,self.ok=data,status,status==200
    async def json(self):return self.data
    async def body(self):return json.dumps(self.data).encode()


class Requests:
    def __init__(self,ids,*,missing=False,changed=False,status=200):
        self.ids=ids;self.calls=[];self.missing=missing;self.changed=changed;self.status=status;self.indices=0
    async def post(self,url,**kw):
        self.calls.append((url,kw))
        assert kw["max_redirects"]==0 and set(kw["data"])=={"jsonrpc","id","params"}
        if url==INDEX_URL:
            self.indices+=1
            ids=self.ids+["new"] if self.changed and self.indices>1 else self.ids
            return Response({"result":{"claimIDs":ids,"totalArchive":0}},self.status)
        assert url==OBJECTS_URL
        ids=kw["data"]["params"]["claimIDs"]
        assert len(ids)<=10
        rows=[{"ID":i,"srID":"rid-"+i,"nmID":123,"status":2,"statusEx":10,
               "userComment":"Описание проблемы","token":"SECRET","userID":"PRIVATE",
               "userAddress":"PRIVATE","actions":["approve1"],"dtUpdate":"2026-12-07T10:00:00Z"} for i in ids]
        return Response({"result":{"claims":rows[:-1] if self.missing else rows}})


async def verified():return True


def test_reads_all_batches_ignores_non_completeness_counter_and_preserves_official(sessions):
    request=Requests([str(i) for i in range(23)])
    with sessions.begin() as db:
        db.add(ReturnSnapshot(account_id="zhelezoglo",request_number="0",rid="rid-0",source="official",
            raw_json='{"id":"0","srid":"rid-0","actions":["rejectcustom"],"status":1}'))
        db.add(ReturnSnapshot(account_id="zhelezoglo",request_number="old",rid="old",source="internal_archive",read_only=True))
        db.add(ReturnSnapshot(account_id="other",request_number="1",source="internal_archive",raw_json='{"marker":"other"}'))
    assert asyncio.run(sync_claim_archive(SimpleNamespace(request=request),{},verified,"sid-zhelezoglo",sessions,pause=0))==23
    assert len(request.calls)==5
    with sessions() as db:
        rows=db.scalars(select(ReturnSnapshot).where(ReturnSnapshot.account_id=="zhelezoglo")).all()
        assert len(rows)==24
        official=next(r for r in rows if r.request_number=="0")
        raw=json.loads(official.raw_json)
        assert official.source=="official" and raw["actions"]==["rejectcustom"] and raw["status"]==1
        assert all(r.source=="internal_archive" and r.read_only for r in rows if r.request_number not in ("0","old"))
        assert all("SECRET" not in (r.raw_json or "") and "PRIVATE" not in (r.raw_json or "") for r in rows)
        other=db.scalar(select(ReturnSnapshot).where(ReturnSnapshot.account_id=="other"))
        assert other.raw_json=='{"marker":"other"}'
        state=db.scalar(select(SyncState).where(SyncState.source==SOURCE))
        assert state.status=="success" and state.last_result_count==23
        health=archive_source_health(db,"zhelezoglo",datetime.now(timezone.utc),scheduled=True)
        assert health["status"]=="saved" and health["last_result_count"]==23
        assert health["collection_success_at"]==health["last_data_at"] and health["collection_attempt_at"]
        assert health["age_seconds"]>=0
    assert asyncio.run(sync_claim_archive(SimpleNamespace(request=Requests([str(i) for i in range(23)])),
                                          {},verified,"sid-zhelezoglo",sessions,pause=0))==23
    with sessions() as db:
        assert len(db.scalars(select(ReturnSnapshot).where(ReturnSnapshot.account_id=="zhelezoglo")).all())==24


@pytest.mark.parametrize("failure",["missing","changed","status","scope"])
def test_failed_walk_never_partially_commits(sessions,failure):
    request=Requests(["a","b"],missing=failure=="missing",changed=failure=="changed",
                     status=429 if failure=="status" else 200)
    async def scope():return failure!="scope"
    with pytest.raises((ValueError,RuntimeError)):
        asyncio.run(sync_claim_archive(SimpleNamespace(request=request),{},scope,"sid-zhelezoglo",sessions,pause=0))
    with sessions() as db:
        assert not db.scalars(select(ReturnSnapshot)).all()
        assert not db.scalars(select(SyncState).where(SyncState.source==SOURCE)).all()


def test_index_and_object_schema_guard():
    for payload in ({},{"error":{"message":"secret"}},{"result":{"claimIDs":["x","x"]}},
                    {"result":{"claimIDs":[True]}},{"result":{"claimIDs":[" x"]}}):
        with pytest.raises(ValueError):claim_ids(payload)
    with pytest.raises(ValueError):claim_ids({"result":{"claimIDs":["x","y"]}},max_items=1)
    for rows in ([{"ID":"other"}],[{"ID":"x","claimID":"other"}],
                 [{"ID":"x","srID":"r","rid":"different"}]):
        with pytest.raises(ValueError):claim_objects({"result":{"claims":rows}},["x"])


def test_empty_archive_does_not_remove_history_or_invent_claims(sessions):
    with sessions.begin() as db:
        db.add(ReturnSnapshot(account_id="zhelezoglo",request_number="kept",source="internal_archive"))
    request=Requests([])
    assert asyncio.run(sync_claim_archive(SimpleNamespace(request=request),{},verified,"sid-zhelezoglo",sessions,pause=0))==0
    assert all(url==INDEX_URL for url,_ in request.calls)
    with sessions() as db:
        assert len(db.scalars(select(ReturnSnapshot)).all())==1
        assert archive_source_health(db,"other",datetime.now(timezone.utc))["last_result_count"] is None
        health=archive_source_health(db,"zhelezoglo",datetime.now(timezone.utc)+timedelta(days=2))
        assert health["status"]=="stale" and health["last_result_count"]==0


def test_independent_archive_schedule_switch_and_saved_empty_result(sessions):
    from app.config import Settings
    from app.seller_product_schedule import refresh_once
    config=Settings(_env_file=None,app_mode="live",active_accounts="zhelezoglo",host="127.0.0.1",
                    database_url="sqlite:///test",adspower_api_url="http://127.0.0.1:50325",seller_return_archive_auto_refresh=True,
                    seller_product_auto_refresh=False,allow_send_messages=False,allow_return_actions=False,
                    allow_review_answers=False,allow_question_answers=False)
    calls=[]
    async def collect(**kw):
        calls.append(kw);return 0
    now=datetime(2026,12,7,10,tzinfo=timezone.utc)
    assert asyncio.run(refresh_once(sessions,config,collect,lambda:now))==["return_archive"]
    assert calls==[{"return_archive":True}]
    assert asyncio.run(refresh_once(sessions,config,collect,lambda:now+timedelta(hours=1)))==[]
    assert asyncio.run(refresh_once(sessions,config,collect,lambda:now+timedelta(days=1)))==["return_archive"]
