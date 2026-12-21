"""Daily local Seller product refresh, owned by the CRM lifespan."""
import asyncio
from datetime import datetime, timedelta, timezone
import logging
from urllib.parse import urlsplit
from sqlalchemy import select, func
from .wb_rate_limits import wb_http_status
from .models import Chat, SyncState, SellerProductDetail, SellerProductFeedbackReport
from .account_registry import pilot_reader_scope

logger = logging.getLogger(__name__)

JOBS = {
    "product_public": ("public_product_card",),
    "product_details": ("seller_product_catalog", "seller_product_prices", "seller_product_full"),
    "product_report": ("seller_product_feedback",),
    "product_metrics": ("seller_product_metrics",),
    "return_archive": ("seller_return_archive",),
}


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


def permitted(settings):
    if not ((settings.seller_product_auto_refresh or settings.seller_return_archive_auto_refresh)
            and not settings.demo_mode and set(settings.active_account_ids) == {"zhelezoglo"}
            and settings.host == "127.0.0.1"
            and urlsplit(settings.adspower_api_url).hostname in ("127.0.0.1", "localhost")
            and settings.database_url.startswith("sqlite:///")):
        return False
    if not any((settings.allow_send_messages, settings.allow_return_actions,
                settings.allow_question_answers, settings.allow_review_answers)):
        return True
    from .finance_sales_schedule import pilot_database
    database = pilot_database(settings)
    return bool(settings.seller_product_server_refresh and settings.public_origin
                and settings.require_existing_database and database and database.is_absolute())


def due(db, job, now):
    for source in JOBS[job]:
        state = db.scalar(select(SyncState).where(SyncState.account_id=="zhelezoglo",SyncState.source==source))
        if state and state.last_sync_at:
            wait = timedelta(hours=3 if wb_http_status(state.last_error) == 429 else 1)
            if state.status in ("error","running") and now-utc(state.last_sync_at)<wait:
                return False
            if state.last_success_at and now-utc(state.last_success_at)<timedelta(days=1):
                continue
        if job=="return_archive":
            return True
        model = SellerProductFeedbackReport if job=="product_report" else SellerProductDetail
        q = select(func.min(model.observed_at)).where(model.account_id=="zhelezoglo")
        if model is SellerProductDetail:
            q=q.where(model.kind==("public" if source=="public_product_card" else "prices" if source.endswith("prices") else "detail" if source.endswith("full") else "metrics" if source.endswith("metrics") else "catalog"))
        oldest=db.scalar(q)
        if not oldest or now-utc(oldest)>=timedelta(days=1):
            return True
        if state and state.status in ("error","running"):
            return True
    return False


def record(sessions, job, status, now, counts=None, error=None):
    with sessions.begin() as db:
        for source in JOBS[job]:
            row=db.scalar(select(SyncState).where(SyncState.account_id=="zhelezoglo",SyncState.source==source))
            if row is None:
                row=SyncState(account_id="zhelezoglo",source=source)
                db.add(row)
            row.status=status
            row.last_error=error
            if status=="running":
                row.last_sync_at=now
            if status=="success":
                row.last_success_at=now
                row.last_result_count=counts[source]


async def refresh_once(sessions, settings, collector=None, clock=None):
    if not permitted(settings):
        return []
    clock=clock or (lambda:datetime.now(timezone.utc))
    with sessions() as db:
        if not pilot_reader_scope(db, settings.active_account_ids):
            return []
        has_products = bool(db.scalar(select(Chat.id).where(Chat.account_id=="zhelezoglo",Chat.is_demo.is_(False),
                                               Chat.article.is_not(None)).limit(1)))
    if collector is None:
        from tools.sync_seller_feedback_fg import main
        from .public_product_refresh import refresh_public
        async def collector(**flags):
            if flags.get("product_public"):
                return await refresh_public(sessions)
            return await main(**flags, scheduled=True)
    attempted=[]
    for job, sources in JOBS.items():
        enabled = settings.seller_return_archive_auto_refresh if job=="return_archive" else settings.seller_product_auto_refresh
        if not enabled or (job != "return_archive" and not has_products):
            continue
        with sessions() as db:
            if not due(db,job,clock()):
                continue
        record(sessions,job,"running",clock())
        attempted.append(job)
        try:
            result=await asyncio.wait_for(collector(**{job:True}),timeout=900)
            if job=="product_details":
                if not isinstance(result,dict) or any(type(result.get(k)) is not int or result[k]<0 for k in ("catalog","prices","detail")):
                    raise ValueError("incomplete")
                counts=dict(zip(sources,(result["catalog"],result["prices"],result["detail"])))
            else:
                if type(result) is not int or result<0:
                    raise ValueError("incomplete")
                counts={sources[0]:result}
            record(sessions,job,"success",clock(),counts=counts)
        except asyncio.CancelledError:
            record(sessions,job,"error",clock(),error="Обновление прервано при остановке CRM.")
            raise
        except Exception as exc:
            code = str(exc) if isinstance(exc,RuntimeError) and str(exc) in ("seller_http_429","seller_http_403","seller_http_401") else ""
            message = "WB ограничил частоту запросов (429)." if code.endswith("429") else (
                "WB отклонил доступ к данным." if code else
                ("Обновление публичных карточек не завершено. Предыдущие данные сохранены." if job == "product_public" else
                 "Обновление не завершено. Проверьте открытый профиль Железогло и вход в Seller."))
            record(sessions,job,"error",clock(),error=message)
            # Public-source failure must not block independent authenticated sources.
            if job == "product_public":
                continue
            # One closed profile or failed session must not cause another attempt immediately.
            break
    return attempted


async def product_refresh_loop(sessions,settings):
    await asyncio.sleep(30)
    while True:
        try:
            await refresh_once(sessions,settings)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Не удалось выполнить цикл планировщика Seller; повтор по расписанию.")
        await asyncio.sleep(900)
