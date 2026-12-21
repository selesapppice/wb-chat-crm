"""Read the IDs and objects actually returned by Seller's archive, without actions."""
import asyncio
from datetime import datetime, timedelta, timezone
from sqlalchemy import select
from .account_registry import expected_supplier_id
from .models import Account, SyncState
from .internal_adapters import _apply_returns
from .return_f12 import _project, _identity_ok

INDEX_URL="https://seller.wildberries.ru/ns/api/suppliers-product-checking/api/v3/claims/getClaimIDs"
OBJECTS_URL="https://seller.wildberries.ru/ns/api/suppliers-product-checking/api/v2/claims/getClaimsObjects"
SOURCE="seller_return_archive"
INDEX_PARAMS={"sort":"dt_desc","isArchive":True,"tabName":"archive"}


def claim_ids(payload, *, max_items=1000):
    if not isinstance(payload,dict) or payload.get("error"):
        raise ValueError("archive_index_response")
    result=payload.get("result")
    ids=result.get("claimIDs") if isinstance(result,dict) else None
    if not isinstance(ids,list) or len(ids)>max_items:
        raise ValueError("archive_index_size")
    if any(not isinstance(i,str) or not i or len(i)>180 or i.strip()!=i for i in ids) or len(set(ids))!=len(ids):
        raise ValueError("archive_index_ids")
    # totalArchive was observed as zero alongside 47 IDs; it is not a completeness counter.
    return ids


def claim_objects(payload, requested):
    if not isinstance(payload,dict) or payload.get("error"):
        raise ValueError("archive_objects_response")
    result=payload.get("result")
    rows=result.get("claims") if isinstance(result,dict) else None
    if not isinstance(rows,list) or len(rows)!=len(requested):
        raise ValueError("archive_objects_missing")
    if any(not isinstance(row,dict) or not isinstance(row.get("ID"),str) for row in rows):
        raise ValueError("archive_objects_identity")
    ids=[row["ID"] for row in rows]
    if len(set(ids))!=len(ids) or set(ids)!=set(requested):
        raise ValueError("archive_objects_identity")
    if any(not _identity_ok((row,), row["ID"]) for row in rows):
        raise ValueError("archive_identity_conflict")
    return [_project(row) for row in rows]


async def collect_archive(context, headers, verify, *, pause=1.5, max_items=1000):
    async def read(url, params):
        if not await verify():
            raise ValueError("seller_identity_changed")
        response=await context.request.post(url,headers=headers,
            data={"jsonrpc":"2.0","id":"crm-claim-archive","params":params},timeout=30000,max_redirects=0)
        if not response.ok:
            raise RuntimeError("seller_http_"+str(response.status))
        if len(await response.body())>2097152:
            raise ValueError("archive_response_size")
        payload=await response.json()
        if not await verify():
            raise ValueError("seller_identity_changed")
        return payload
    ids=claim_ids(await read(INDEX_URL,INDEX_PARAMS),max_items=max_items)
    claims=[]
    for offset in range(0,len(ids),10):
        await asyncio.sleep(pause)
        batch=ids[offset:offset+10]
        claims.extend(claim_objects(await read(OBJECTS_URL,{"claimIDs":batch}),batch))
    await asyncio.sleep(pause)
    if set(claim_ids(await read(INDEX_URL,INDEX_PARAMS),max_items=max_items))!=set(ids):
        raise ValueError("archive_index_changed")
    return claims


async def sync_claim_archive(context, headers, verify, supplier_id, sessions, *, pause=1.5):
    account="zhelezoglo"
    with sessions() as db:
        profile=db.get(Account,account)
        if not profile or not profile.enabled or not supplier_id or expected_supplier_id(db,account)!=supplier_id:
            raise ValueError("seller_scope")
    started=datetime.now(timezone.utc)
    claims=await collect_archive(context,headers,verify,pause=pause)
    if not await verify():
        raise ValueError("seller_identity_changed")
    # All batches and a stable second index are required; failures preserve prior local records.
    with sessions.begin() as db:
        profile=db.get(Account,account)
        if not profile or not profile.enabled or expected_supplier_id(db,account)!=supplier_id:
            raise ValueError("seller_scope")
        _apply_returns(db,account,{"result":{"claims":claims}},started,archive=True)
        state=db.scalar(select(SyncState).where(SyncState.account_id==account,SyncState.source==SOURCE))
        if state is None:
            state=SyncState(account_id=account,source=SOURCE);db.add(state)
        state.status="success";state.last_error=None
        state.last_sync_at=started;state.last_success_at=datetime.now(timezone.utc)
        state.last_result_count=len(claims)
    print("seller_archive_saved",len(claims),flush=True)
    return len(claims)


def archive_source_health(db, account_id, now, *, scheduled=False):
    row=db.scalar(select(SyncState).where(SyncState.account_id==account_id,SyncState.source==SOURCE))
    def iso(value):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat() if value else None
    last=iso(row.last_success_at) if row else None
    stale=last is not None and now-datetime.fromisoformat(last)>=timedelta(days=1)
    status=row.status if row and row.status in ("error","running") else "stale" if stale else "saved" if last else "pending"
    labels={"error":"Ошибка обновления","running":"Обновляется","stale":"Нужно обновить","saved":"Сохранено","pending":"Ещё не загружено"}
    return dict(id=SOURCE,label="Архив заявок Seller",status=status,status_label=labels[status],
        last_attempt_at=iso(row.last_sync_at) if row else None,last_success_at=last,last_data_at=last,
        collection_attempt_at=iso(row.last_sync_at) if row else None,collection_success_at=last,
        age_seconds=max(0,int((now-datetime.fromisoformat(last)).total_seconds())) if last else None,
        last_result_count=row.last_result_count if row else None,
        result_label=("Заявок по последнему полученному списку: "+str(row.last_result_count) if last else "Список ещё не получен"),
        last_error=row.last_error if row and row.last_error in (
            "Обновление прервано при остановке CRM.","WB ограничил частоту запросов (429).",
            "WB отклонил доступ к данным.","Обновление не завершено. Проверьте открытый профиль Железогло и вход в Seller.") else None,
        can_retry=False,retry_at=None,manual_import=True,scheduled=scheduled,
        retry_reason=("Обновляется раз в сутки через открытый профиль Железогло. " if scheduled else "Ручной сбор через профиль Железогло. ")+
          "Полнота всей истории WB не подтверждена. Сбор не меняет решения по заявкам.")
