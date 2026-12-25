from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import time
import logging
import re
import secrets
import sqlite3
from contextlib import asynccontextmanager, closing, nullcontext
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, StrictBool, StringConstraints
from sqlalchemy import and_, case, exists, func, literal_column, or_, select, text, tuple_, update
from sqlalchemy.orm import Session, selectinload
from sqlalchemy.exc import DBAPIError, IntegrityError, TimeoutError as PoolTimeout

from . import STATIC_REVISION, chat_delta, response_cache, two_factor, watch_state
from .first_access import check_first_access, credential_path, prepare_first_access
from .chat_delivery import chat_samples
from .chat_uploads import SendMessageBody, read_chat_message
from .chat_cards import media_revision
from .account_registry import (
    current_browser_profile, enabled_account_filter, enabled_account_ids, is_enabled_account,
    LEGACY_ACCOUNT_IDS, official_supplier_id, other_supplier_owner, paired_supplier_id, registered_account_id, reserve_registry_write,
    set_viewer_accounts, viewer_accounts,
)
from .config import get_settings
from .background_release import await_initial_release, start_guarded_task
from .cabinet_write_policy import WRITE_KINDS, WriteKind, allowed as cabinet_write_allowed, require_allowed
from .customer_media import message_attachments
from .media_delivery import MediaDelivery, build_cache, maintain_cache
from .bridge_heartbeat import (
    INTERVAL_SECONDS, TIMEOUT_SECONDS, Heartbeat, ReconnectRequired, UnconfirmedBinding, record_heartbeat,
)
from .case_services import (
    _good_card,
    account_data_revision,
    case_card_payload,
    enrich_account_case_data,
    record_source_failure,
)
from .chat_filters import build_chat_filter_conditions
from .chat_activity import activity_column, visible_activity
from .database import SessionLocal, create_schema, prune_sync_logs, refresh_statistics
from .local_backup import (
    RuntimeDatabaseLock, create_backup, periodic_backup_loop,
    sqlite_database_path, startup_migration_needed,
)
from .restore_protection import check_external_send
from . import access_policy, ecomos_sso, owner_telegram
from .access_control import (
    ALL_PERMISSIONS, PRESETS, READ_ONLY, catalog as access_catalog, dump_profile, landing as access_landing,
    owner_user_id, parse_profile, resolve as resolve_access, source_visible, totp_active, validate_grant,
    visible_read_counts,
)
from .owner_admin import router as owner_admin_router
from .models import (
    Account, CabinetRegistration, CabinetWritePermission, CabinetWritePermissionEvent, Chat, ChatNote, InternalWbAccountBinding, InternalWbBridgeSession,
    InternalWbEndpointSchema, InternalWbObservation,
    ChatSendReceipt, CrmOwner, Message, SyncLog, SyncState, User, UserAccessEvent, UserAccessProfile, UserSession, utcnow,
)
from .internal_bridge import (
    BridgeError, clear_observations, ingest as ingest_internal,
    pair as pair_internal, purge_observations,
)
from .models import CabinetReadActivation, CabinetReadBinding
from .services import (_known_datetime, account_token, ensure_accounts, environment_token, legacy_token_owners,
                       official_credential, seed_demo_data, sync_account)
from .staff_analytics import router as staff_analytics_router
from .chat_read_coverage import begin_read_coverage, chat_message_revision, mark_read_at_revision, reconcile_unread
from .return_decisions import ReturnDecisionBody, apply_decision, decision_view, find_snapshot
from .source_status import OFFICIAL_READ_SOURCES, retry_gate, source_panel, sync_one_official_source
from .secret_store import TokenStoreError, delete_token, save_token
from .reporting import chat_report_summary, router as reporting_router
from .request_guard import require_own_page
from .cabinet_catalog import cabinet_directory
from .product_analytics import router as product_analytics_router
from .finance_analytics import router as finance_analytics_router
from .finance_export import router as finance_export_router
from .overview_export import router as overview_export_router
from .report_operations import OPERATION_LABELS
from .report_export import router as report_export_router
from .report_periods import router as report_period_router
from .review_catalog import product_cards
from .order_feed_adapter import safe_product_photo
from .return_links import identifiers
from .daily_reports import daily_report_loop, router as daily_report_router
from .ai_settings import router as ai_settings_router
from .ai_work import router as ai_work_router
from .review_ai_import import router as review_ai_import_router
from .activity_journal import router as activity_router
from .infrastructure import monitor_infrastructure, router as infrastructure_router
from .negative_feedback import router as negative_feedback_router
from .pult_analytics import router as pult_analytics_router
from .pult_access import GrantUpdate, UserPultGrant, grants_for
from .pult_ai import router as pult_ai_router
from .reply_templates import NewReplyTemplate, TemplateKind, create_template, delete_template, template_list
from .navigation_counts import personal_unread, personal_counts, buyer_message_watermarks, saved_chat_counts, saved_read_counts
from .workspace_modules import router as workspace_router
from .wb_rate_limits import wb_http_status, WBQuotaWait, configure_wb_quota, wb_quota_tier, wb_token_tier
from .wb_case_client import WBCaseClient
from .wb_client import WBAPIError, WBChatClient
from .wb_token_identity import TokenIdentityError, declared_seller_id
from .user_auth import (
    require_operations_access, require_owner_admin,
    AUTH_COOKIE, SESSION_HOURS, Principal, clear_login_failures, hash_password,
    issue_session, login_allowed, normalize_login, principal_for_token,
    record_login_failure, revoke_token, users_exist, verify_password,
)


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("wb-chat-crm")
settings = get_settings()
ROOT = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=ROOT / "templates")
auth_session_factory = SessionLocal
sync_locks: dict[str, asyncio.Lock] = {}
case_sync_locks: dict[str, asyncio.Lock] = {}
APP_VERSION = "0.5.0"


def get_db(request: Request):
    session = SessionLocal()
    session.info["reader_id"] = getattr(getattr(request.state, "auth_user", None), "id", None)
    try:
        yield session
    finally:
        session.close()


DbSession = Annotated[Session, Depends(get_db)]


def run_sync_in_worker(account_id: str) -> dict[str, Any]:
    """Run chat sync in a worker with its own event loop and database session."""
    with SessionLocal() as session:
        return asyncio.run(sync_account(session, settings, account_id))


async def run_sync(account_id: str) -> dict[str, Any]:
    lock = sync_locks.setdefault(account_id, asyncio.Lock())
    if lock.locked():
        return {"status": "syncing", "chats": 0, "events": 0}
    async with lock:
        return await asyncio.to_thread(run_sync_in_worker, account_id)


def run_case_sync_in_worker(account_id: str) -> dict[str, Any]:
    with SessionLocal() as session:
        if not is_enabled_account(session, account_id, settings.active_account_ids):
            return {"status": "disabled", "changed": False}
        token = official_credential(session, settings, account_id).token
        return asyncio.run(enrich_account_case_data(session, settings, account_id, token))


def run_source_in_worker(account_id: str, source: str) -> dict[str, Any]:
    with SessionLocal() as session:
        if not is_enabled_account(session, account_id, settings.active_account_ids):
            return {"error": "Кабинет отключён"}
        token = official_credential(session, settings, account_id).token
        if not token:
            return {"error": "Для проверки нужен действующий API-токен с подтверждённым SID этого кабинета"}
        try:
            return asyncio.run(sync_one_official_source(session, settings, account_id, token, source))
        except WBQuotaWait:
            raise
        except Exception as exc:
            logger.warning("Ручной повтор источника %s/%s завершился ошибкой", account_id, source)
            return record_source_failure(session, account_id, source, exc, token)


async def run_case_sync(account_id: str) -> dict[str, Any]:
    lock = case_sync_locks.setdefault(account_id, asyncio.Lock())
    if lock.locked():
        return {"status": "syncing", "changed": False}
    async with lock:
        return await asyncio.to_thread(run_case_sync_in_worker, account_id)


def _background_account_ids():
    with SessionLocal() as db:
        return enabled_account_ids(db, settings.active_account_ids)


SYNC_WATCHDOG_SECONDS = 300


async def _run_background_round(worker, label, slots=None, *, only=None):
    try:
        accounts = await asyncio.to_thread(_background_account_ids)
    except Exception:
        logger.error("Не удалось прочитать список кабинетов для фоновой задачи %s", label)
        return
    cold_interval = settings.cold_sync_interval_seconds
    if label == "чатов":
        cold_interval = min(60, cold_interval)
    due = [key for key in accounts if (only is None or key in only) and watch_state.should_run(
        label, key, settings.watch_ttl_seconds, cold_interval)]
    # Give active cabinets first access to the limited sync slots.
    due.sort(key=lambda key: not watch_state.is_hot(key, settings.watch_ttl_seconds))
    if slots is None:
        slots = asyncio.Semaphore(max(1, settings.sync_concurrency))
    last_admitted = time.monotonic()

    async def one(account_id):
        nonlocal last_admitted
        while True:
            remaining = SYNC_WATCHDOG_SECONDS - (time.monotonic() - last_admitted)
            if remaining <= 0:
                logger.warning("Нет свободного слота для обновления %s кабинета %s", label, account_id)
                return
            try:
                await asyncio.wait_for(slots.acquire(), timeout=remaining)
                break
            except asyncio.TimeoutError:
                if time.monotonic() - last_admitted >= SYNC_WATCHDOG_SECONDS:
                    logger.warning("Нет свободного слота для обновления %s кабинета %s", label, account_id)
                    return

        last_admitted = time.monotonic()
        try:
            task = asyncio.create_task(_sync_one_account(worker, label, account_id))
        except BaseException:
            slots.release()
            raise
        task.add_done_callback(lambda _: slots.release())
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=SYNC_WATCHDOG_SECONDS)
        except asyncio.TimeoutError:
            logger.warning("Обновление %s для кабинета %s идёт дольше %s с, слот остаётся занят",
                           label, account_id, SYNC_WATCHDOG_SECONDS)
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
        except asyncio.CancelledError:
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
            raise

    pending = await asyncio.gather(*(one(key) for key in due))
    return {key for key in pending if key is not None}


async def _sync_one_account(worker, label, account_id):
    try:
        if not await asyncio.to_thread(account_token, settings, account_id):
            return
        watch_state.mark_run(label, account_id)
        result = await worker(account_id)
        if result.get("more_events"):
            watch_state.continue_next_round(label, account_id)
            return account_id
        elif result.get("status") == "partial":
            logger.warning("Частичное обновление %s для кабинета %s", label, account_id)
    except Exception:
        logger.warning("Ошибка фонового обновления %s для кабинета %s", label, account_id)


async def background_sync_loop() -> None:
    last_stats = time.monotonic()
    slots = asyncio.Semaphore(max(1, settings.sync_concurrency))
    while True:
        next_round = time.monotonic() + max(settings.sync_interval_seconds, 10)
        if not settings.demo_mode:
            # Give every enabled account its turn before continuing large archives.
            # Only streams with an advancing cursor get extra turns between normal polls.
            pending = await _run_background_round(run_sync, "чатов", slots)
            while pending and time.monotonic() + 1.5 < next_round:
                await asyncio.sleep(1.5)
                pending = await _run_background_round(run_sync, "чатов", slots, only=pending)
            if time.monotonic() - last_stats >= 6 * 3600:
                last_stats = time.monotonic()
                try:
                    await asyncio.to_thread(prune_sync_logs)
                    await asyncio.to_thread(refresh_statistics)
                except Exception:
                    logger.warning("Не удалось обновить статистику планировщика БД")
        await asyncio.sleep(max(1.5, next_round - time.monotonic()))


async def background_case_sync_loop() -> None:
    # Give chat sync a head start to save goodCard.rid and nmID.
    await asyncio.sleep(2)
    slots = asyncio.Semaphore(max(1, settings.sync_concurrency))
    while True:
        if not settings.demo_mode:
            await _run_background_round(run_case_sync, "карточек", slots)
        await asyncio.sleep(max(settings.case_sync_interval_seconds, 15))


def _managed_demo() -> bool:
    """Only desktop demos may run before the first user is provisioned."""
    return settings.demo_mode and settings.require_existing_database


def _check_demo_database(path: Path) -> None:
    # The application engine enables WAL and can create files. Check read-only
    # before opening an application session or applying any migrations.
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT id FROM users WHERE active = 1 LIMIT 1").fetchone():
                return
    except sqlite3.Error as exc:
        raise RuntimeError("Не удалось проверить пользователей демо-базы CRM.") from exc
    raise RuntimeError("В демо-базе CRM нет активных пользователей.")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    database_path = sqlite_database_path(settings.database_url)
    if settings.require_existing_database:
        if not database_path or not database_path.is_file() or database_path.stat().st_size < 100:
            raise RuntimeError("Рабочая база CRM недоступна. Создание пустой базы отключено.")
    backup_active = settings.backup_enabled and not settings.demo_mode and database_path is not None
    with RuntimeDatabaseLock(database_path) if database_path is not None else nullcontext():
        if _managed_demo():
            _check_demo_database(database_path)
        # Schema creation also runs data backfills. Existing data must have a
        # verified pre-migration snapshot even if periodic backups are off.
        if not settings.demo_mode and database_path is not None and startup_migration_needed(database_path):
            await asyncio.to_thread(
                create_backup, database_path, directory=settings.backup_directory or None,
                reason="before_migration", app_version=APP_VERSION, keep_last=3,
                reserve_mib=settings.backup_free_reserve_mib,
                margin_mib=settings.backup_space_margin_mib,
            )
        create_schema()
        with SessionLocal() as session:
            if _managed_demo() and session.scalar(select(User.id).where(User.active.is_(True)).limit(1)) is None:
                raise RuntimeError("В демо-базе CRM нет активных пользователей.")
            if not settings.demo_mode and not users_exist(session):
                prepare_first_access(database_path)
            ensure_accounts(session, settings)
            if not settings.demo_mode:
                for cabinet in enabled_account_ids(session, settings.active_account_ids):
                    begin_read_coverage(session, cabinet)
                session.commit()
            seed_demo_data(session, settings)
        quota_path = database_path.with_suffix(database_path.suffix + ".wb-limits") if database_path and not settings.demo_mode else None
        previous_quota = configure_wb_quota(quota_path)
        media_cache = build_cache(settings)
        _app.state.media_delivery = MediaDelivery(media_cache)
        media_task = asyncio.create_task(maintain_cache(media_cache)) if media_cache else None
        hold = (asyncio.create_task(await_initial_release(settings.background_hold_file))
                if settings.background_hold_file is not None else None)
        from .product_result_sync import read_only, refresh_loop
        reader_settings = settings.model_copy(update={"allow_send_messages": False}) if settings.public_origin else settings
        report_reader = (start_guarded_task(hold, refresh_loop, SessionLocal, reader_settings, _app.state.media_delivery)
                         if read_only(reader_settings) and settings.require_existing_database and
                         settings.adspower_api_url.rstrip("/") == "http://127.0.0.1:50325" else None)
        from .seller_product_schedule import permitted, product_refresh_loop
        product_task = start_guarded_task(hold, product_refresh_loop, SessionLocal, settings) if permitted(settings) else None
        from .finance_sales_schedule import permitted as finance_permitted, finance_sales_loop
        finance_task = start_guarded_task(hold, finance_sales_loop, SessionLocal, settings) if finance_permitted(settings) else None
        task = start_guarded_task(hold, background_sync_loop)
        case_task = start_guarded_task(hold, background_case_sync_loop)
        daily_task = asyncio.create_task(daily_report_loop(SessionLocal)) if database_path is not None else None
        monitor_task = asyncio.create_task(monitor_infrastructure(SessionLocal, settings)) if database_path is not None and not settings.demo_mode else None
        backup_task = asyncio.create_task(periodic_backup_loop(
            database_path, directory=settings.backup_directory or None,
            interval_hours=max(settings.backup_interval_hours, 1),
            critical_interval_minutes=max(settings.backup_critical_interval_minutes, 1),
            keep_critical=max(settings.backup_keep_critical, 1),
            keep_last=max(settings.backup_keep_last, 1), app_version=APP_VERSION,
            reserve_mib=settings.backup_free_reserve_mib,
            margin_mib=settings.backup_space_margin_mib,
        )) if backup_active else None
        try:
            yield
        finally:
            tasks = (task, case_task, backup_task, monitor_task, daily_task, media_task, product_task, finance_task, report_reader, hold)
            for pending in tasks:
                if pending is not None:
                    pending.cancel()
            for pending in tasks:
                if pending is not None:
                    try:
                        await pending
                    except asyncio.CancelledError:
                        pass

            configure_wb_quota(previous_quota)


app = FastAPI(title="CRM чатов", version=APP_VERSION, lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)


@app.exception_handler(WBQuotaWait)
async def wb_quota_response(_request: Request, exc: WBQuotaWait):
    return JSONResponse({"detail": str(exc)}, status_code=429, headers={"Retry-After": str(exc.seconds)})


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    if request.url.path.startswith("/api/owner/"):
        return JSONResponse({"detail": "Проверьте введённые данные"}, status_code=422)
    if request.url.path.startswith("/api/auth/"):
        return JSONResponse({"detail": "Проверьте имя, логин и длину пароля"}, status_code=422)
    # Default validation errors may echo the rejected input, including a whole JSON object.
    if request.url.path == "/api/local-settings/api-tokens":
        return JSONResponse({"detail": "invalid_token_request"}, status_code=422)
    return await request_validation_exception_handler(request, exc)


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
app.include_router(workspace_router)
app.include_router(reporting_router)
app.include_router(staff_analytics_router)
app.include_router(product_analytics_router)
app.include_router(finance_analytics_router)
app.include_router(finance_export_router)
app.include_router(overview_export_router)
app.include_router(report_export_router)
app.include_router(report_period_router)
app.include_router(daily_report_router)
app.include_router(ai_settings_router)
app.include_router(ai_work_router)
app.include_router(review_ai_import_router)
app.include_router(infrastructure_router)
app.include_router(activity_router)
app.include_router(negative_feedback_router)
app.include_router(pult_analytics_router)
app.include_router(owner_admin_router)
app.include_router(pult_ai_router)


@app.get(ecomos_sso.START, include_in_schema=False)
def start_ecomos(request: Request):
    return ecomos_sso.start(request, auth_session_factory)


@app.post(ecomos_sso.CALLBACK, include_in_schema=False)
async def callback_ecomos(request: Request):
    return await ecomos_sso.callback(request, auth_session_factory, settings.crm_sso_secret.get_secret_value())


_AUTH_PUBLIC_PATHS = {
    "/login", "/api/health", "/api/auth/status", "/api/auth/setup",
    "/api/auth/login", "/api/auth/logout", "/favicon.ico",
}
_LOGIN_ATTEMPT_COOKIE = "wb_crm_login_attempt"


def _login_context(cookie, path):
    # A busy analytics read can exhaust the connection pool. Wait in a worker,
    # so the event loop can finish earlier requests and release their sessions.
    with auth_session_factory() as db:
        configured = users_exist(db)
        principal = principal_for_token(db, cookie) if configured else None
        grants = None
        if principal and principal.role == "employee" and path.startswith(("/api/analytics/pult", "/api/pult/ai")):
            grants = grants_for(db, principal.id)
        return configured, principal, grants


@app.middleware("http")
async def require_crm_login(request: Request, call_next):
    """Only the isolated demo can open without provisioning the first user."""
    path = request.url.path
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        response_cache.clear_ttl()
    if path in {ecomos_sso.START, ecomos_sso.CALLBACK}:
        if not ecomos_sso.crm_host(request) or settings.demo_mode or not settings.public_origin:
            return JSONResponse({"detail": "not_found"}, status_code=404)
        return await call_next(request)
    if ecomos_sso.crm_host(request) and request.method not in {"GET", "HEAD", "OPTIONS"}:
        origins = request.headers.getlist("origin")
        if origins and origins != ["https://" + ecomos_sso.CRM_HOST]:
            return JSONResponse({"detail": "origin_mismatch"}, status_code=403)
    if path in _AUTH_PUBLIC_PATHS or path.startswith("/static/"):
        return await call_next(request)
    if path.startswith("/api/internal-wb/") and not _managed_demo() and not request.cookies.get(AUTH_COOKIE):
        return await call_next(request)
    configured, principal, grants = await asyncio.to_thread(_login_context, request.cookies.get(AUTH_COOKIE), path)
    if grants is not None:
        request.state.pult_grants = grants
    if not configured and settings.demo_mode and not _managed_demo() and path not in {"/api/reports", "/api/report-export.xlsx"}:
        return await call_next(request)
    if principal is None or request.headers.get("x-crm-user", str(principal.id)) != str(principal.id):
        if path.startswith("/api/"):
            return JSONResponse({"detail": "login_required"}, status_code=401)
        target = {"/operations": "/login?next=operations", "/users": "/login?next=users"}.get(path, "/login")
        if path == "/" and request.query_params.get("settings") in {"accounts", "security", "sources", "integrations"}:
            target = "/login?next=" + request.query_params["settings"]
        return RedirectResponse(target, status_code=303)
    if READ_ONLY in principal.permissions and not access_policy.viewer_allowed(request.method, path):
        return JSONResponse({"detail": "Этой учётной записи доступен только просмотр"}, status_code=403)
    if path.startswith("/api/internal-wb/"):
        return await call_next(request)
    rule = access_policy.requirement(request.method, path)
    if not access_policy.allowed(principal, rule):
        if request.method in {"GET", "HEAD"} and path in {"/", "/workspace", "/operations"}:
            target = access_landing(principal.permissions, principal.is_owner)
            if target is None:
                return templates.TemplateResponse(request=request, name="no_access.html", status_code=403,
                                                  context={"static_revision": STATIC_REVISION, "user": principal})
            if target.split("?", 1)[0] != path:
                return RedirectResponse(target, status_code=303)
        owner_step = rule in (access_policy.ADMIN, None) and principal.is_owner
        return JSONResponse({"detail": "owner_second_factor_required" if owner_step else
                             "Нет доступа к этому разделу. Обратитесь к владельцу CRM"}, status_code=403)
    request.state.auth_user = principal
    token = set_viewer_accounts(principal.visible_accounts_json, read_only=READ_ONLY in principal.permissions)
    refresh_token = response_cache.manual_report.set(
        request.method == "GET" and request.headers.get("x-crm-refresh-report") == "1"
        and path.startswith(("/api/workspace/analytics", "/api/analytics/", "/api/report")))
    try:
        return await call_next(request)
    finally:
        response_cache.manual_report.reset(refresh_token)
        viewer_accounts.reset(token)


@app.middleware("http")
async def local_database_availability(request: Request, call_next):
    try:
        response = await call_next(request)
    except (DBAPIError, PoolTimeout) as exc:
        error_code = getattr(getattr(exc, "orig", None), "sqlite_errorcode", None)
        if not isinstance(exc, PoolTimeout) and (error_code is None or (error_code & 255) not in {
            sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_CANTOPEN,
            sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB,
            sqlite3.SQLITE_FULL, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_PERM,
        }):
            raise
        # Authentication also reads SQLite. When it cannot run, expose no protected data.
        logger.warning("CRM database unavailable (%s)", "pool timeout" if error_code is None else f"SQLite code {error_code}")
        if request.url.path.startswith("/api/"):
            response = JSONResponse({"code": "local_database_unavailable",
                                     "detail": "Локальная база CRM сейчас недоступна."}, status_code=503)
        else:
            response = templates.TemplateResponse(request=request, name="database_unavailable.html",
                                                  context={"static_revision": STATIC_REVISION}, status_code=503)

    if not request.url.path.startswith("/static/"):
        nested = response.status_code == 200 and getattr(request.state, "settings_view", False)
        if ecomos_sso.crm_host(request) and request.url.path in {
                "/", "/workspace", "/operations", ecomos_sso.START, ecomos_sso.CALLBACK}:
            # The settings iframe has both the CRM workspace and EcomOS as ancestors.
            parents = ("'self' " if nested else "") + ecomos_sso.ECOMOS
            response.headers["Content-Security-Policy"] = "frame-ancestors " + parents
            if "X-Frame-Options" in response.headers:
                del response.headers["X-Frame-Options"]
        elif nested:
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            response.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
        else:
            response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = (
            "no-referrer" if request.url.path.startswith("/sso/") else "same-origin")
        response.headers["Cache-Control"] = "no-store, max-age=0"
        response.headers["Pragma"] = "no-cache"
    response.headers["X-CRM-Version"] = APP_VERSION
    return response


class CabinetWritePermissionBody(BaseModel):
    enabled: StrictBool
    expected_enabled: StrictBool


class CabinetReadingBody(BaseModel):
    enabled: StrictBool
    expected_enabled: StrictBool


class LocalApiTokenBody(BaseModel):
    account_id: str = Field(min_length=1, max_length=40)
    token: str = Field(min_length=1, max_length=20_000)


class RegisterCabinetBody(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160, pattern=r"^[^\x00-\x1f\x7f]+$")]
    supplier_id: UUID
    existing_account_id: Literal["zhelezoglo", "darashina", "pobeda"] | None = None


class CabinetProfileBody(BaseModel):
    profile_id: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80, pattern=r"^[a-zA-Z0-9_-]*$")]
    entity_name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=160, pattern=r"^[^\x00-\x1f\x7f]*$")] = ""
    version: int = Field(ge=0)


class UserCredentials(BaseModel):
    login: str = Field(min_length=3, max_length=48)
    display_name: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=12, max_length=200)


class SetupUserBody(UserCredentials):
    first_password: str | None = Field(default=None, max_length=200)


class VerifyIdentityBody(BaseModel):
    password: str = Field(min_length=1, max_length=200)
    owner_code: str | None = Field(default=None, max_length=64)
    challenge_id: str | None = Field(default=None, max_length=48)


class FactorCodeBody(VerifyIdentityBody):
    code: str = Field(min_length=1, max_length=64)


class LoginUserBody(BaseModel):
    code: str | None = Field(default=None, max_length=64)
    challenge_id: str | None = Field(default=None, max_length=48)
    login: str = Field(min_length=1, max_length=48)
    password: str = Field(min_length=1, max_length=200)


class CreateUserBody(UserCredentials):
    role: Literal["employee", "manager", "developer"] = "employee"
    permissions: list[Annotated[str, StringConstraints(max_length=40)]] | None = Field(default=None, max_length=40)


class EditUserBody(BaseModel):
    display_name: str | None = Field(default=None, max_length=120)
    role: Literal["employee", "manager", "developer"] | None = None
    active: bool | None = None
    password: str | None = Field(default=None, min_length=12, max_length=200)
    current_password: str | None = Field(default=None, max_length=200)
    permissions: list[Annotated[str, StringConstraints(max_length=40)]] | None = Field(default=None, max_length=40)
    profile_version: int | None = Field(default=None, ge=0)


class InternalPairBody(BaseModel):
    account_id: str = Field(min_length=1, max_length=80)
    supplier_id: str = Field(min_length=1, max_length=120)
    confirm: bool = False
    profile_version: int | None = Field(default=None, ge=0)


class InternalIngestBody(BaseModel):
    question_indicators: dict[str, list[Literal["sales_impact", "product_specs"]]] = Field(default_factory=dict, max_length=500)
    event_id: str = Field(min_length=1, max_length=80)
    account_id: str = Field(min_length=1, max_length=80)
    supplier_id: str = Field(min_length=1, max_length=120)
    source_key: str = Field(default="discovery", max_length=80)
    passive_observation: bool = False
    observed_at: str | None = None
    request: dict[str, Any]
    response: Any
    schema_version: int = 1
    profile_version: int | None = Field(default=None, ge=0)


class ChatNoteBody(BaseModel):
    account_id: str = Field(min_length=1, max_length=80)
    text: str = Field(default="", max_length=10_000)
    author: str | None = Field(default=None, max_length=120)


def require_internal_bridge(request: Request) -> None:
    if not settings.enable_internal_wb_capture:
        raise HTTPException(404, "Внутренний мост WB выключен")
    if (request.client is None or request.client.host not in {"127.0.0.1", "::1", "testclient"}
            or request.url.scheme != "http"
            or request.url.hostname not in {"127.0.0.1", "::1", "localhost", "testserver"}
            or any(header in request.headers for header in (
                "forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip", "via"
            ))):
        raise HTTPException(403, "Внутренний мост доступен только локально")
    secret = request.headers.get("x-wb-bridge-secret", "")
    if not settings.wb_internal_bridge_secret or not secrets.compare_digest(secret, settings.wb_internal_bridge_secret):
        raise HTTPException(401, "Неверный секрет внутреннего моста")
    origin = request.headers.get("origin")
    if origin and origin not in {"https://seller.wildberries.ru", "http://127.0.0.1:8810"}:
        raise HTTPException(403, "Недопустимый Origin")


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    # SQLite returns stored UTC timestamps without an offset. Include it so
    # a browser in Moscow renders the same instant used by the chat filters.
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()


def _age_seconds(value: datetime | None) -> int | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return max(0, int((datetime.now(timezone.utc) - value).total_seconds()))


def account_payload(db: Session, account: Account) -> dict[str, Any]:
    can_send = settings.demo_mode or (settings.allow_send_messages
                                     and cabinet_write_allowed(db, settings, account.id, "chat"))
    return {
        "id": account.id,
        "name": account.name,
        "status": account.status,
        "last_sync_at": iso(account.last_sync_at),
        "last_error": account.last_error,
        "configured": bool(official_credential(db, settings, account.id).token),
        "mode": "demo" if settings.demo_mode else "live",
        "message_mode": "simulated" if settings.demo_mode else "enabled" if can_send else "read_only",
        "can_send_messages": can_send,
        "return_actions_enabled": (not settings.demo_mode and settings.allow_return_actions
                                   and cabinet_write_allowed(db, settings, account.id, "return")),
    }


def chat_payload(chat: Chat, account_name: str | None = None, *, activity=None) -> dict[str, Any]:
    stamp, preview = activity if activity is not None else (chat.updated_at, chat.preview)
    return {
        "id": chat.id,
        "account_id": chat.account_id,
        "account_name": account_name or (chat.account.name if chat.account else ""),
        "wb_chat_id": chat.wb_chat_id,
        "media_revision": media_revision(chat),
        "buyer_name": chat.buyer_name,
        "article": chat.article,
        "seller_article": chat.seller_article,
        "product": chat.product,
        "preview": preview,
        "unread": chat.unread,
        "review_status": "Статус не определён" if chat.is_demo else chat.review_status,
        "updated_at": iso(stamp),
        "is_demo": chat.is_demo,
    }


def chat_product_photos(db: Session, chats: list[Chat]) -> dict[int, str]:
    eligible = {}
    for chat in chats:
        article = chat.article
        if not article or not article.isascii() or not article.isdigit() or chat.is_demo:
            continue
        declared = identifiers(_good_card(chat), ("nmID", "nmId", "nm_id"))
        if declared - {article}:
            continue
        eligible[chat.id] = (chat.account_id, article)
    keys = sorted(set(eligible.values()))
    cards = {}
    for offset in range(0, len(keys), 400):
        cards.update(product_cards(db, keys[offset:offset + 400]))
    photos = {}
    for chat_id, key in eligible.items():
        card = cards.get(key, {})
        if identifiers(card, ("nmID", "nmId", "nm_id")) - {key[1]}:
            continue
        photo = safe_product_photo(card.get("photo_url"))
        if photo and f"/{key[1]}/images/" in photo:
            photos[chat_id] = photo
    return photos


def message_payload(message: Message) -> dict[str, Any]:
    # Only an API-originated WB event can echo a CRM send. Some old events
    # omit source, so send a negative hint for known non-API authors only.
    origin = {}
    if message.sender == "seller":
        try:
            event = json.loads(message.raw_json or "{}")
        except (TypeError, ValueError):
            event = {}
        if isinstance(event, dict):
            if message.delivery_status == "received" and event.get("source") == "seller-portal":
                origin["seller_portal"] = True
            if message.delivery_status in ("sent", "simulated") and event.get("sent_files"):
                origin["sent_files"] = event["sent_files"]
    return {
        **origin,
        "id": message.id,
        "sender": message.sender,
        "text": message.text,
        "occurred_at": iso(message.occurred_at),
        "attachment_url": message.attachment_url,
        "media_files": [item.view(message, "chat") for item in message_attachments(message)],
        "delivery_status": message.delivery_status,
    }


def _page_cursor(kind: str, account_id: str, scope: str, occurred_at: datetime, row_id: int) -> str:
    raw = json.dumps([1, kind, account_id, scope, occurred_at.isoformat(), row_id], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def _read_page_cursor(value: str, kind: str, account_id: str, scope: str) -> tuple[datetime, int]:
    try:
        raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
        if len(raw) > 400:
            raise ValueError("cursor_too_large")
        version, actual_kind, actual_account, actual_scope, timestamp, row_id = json.loads(raw)
        if (version, actual_kind, actual_account, actual_scope) != (1, kind, account_id, scope):
            raise ValueError("cursor_scope_mismatch")
        point = datetime.fromisoformat(timestamp)
        if not isinstance(row_id, int) or isinstance(row_id, bool) or row_id < 1:
            raise ValueError("cursor_row_invalid")
        return point, row_id
    except (ValueError, TypeError, UnicodeDecodeError, KeyError, IndexError, binascii.Error) as exc:
        raise HTTPException(422, "Курсор страницы не подходит к выбранному кабинету или фильтру") from exc


def _older_than(model, column, point: datetime, row_id: int):
    return or_(column < point, and_(column == point, model.id < row_id))


def enforce_message_send_policy(*, simulated: bool, allow_real_sends: bool) -> None:
    if not simulated and not allow_real_sends:
        raise HTTPException(
            403,
            "CRM работает только на чтение. Для реальной отправки задайте ALLOW_SEND_MESSAGES=true и перезапустите программу",
        )


def fallback_product(chat: Chat) -> dict[str, Any]:
    return {
        "nm_id": int(chat.article) if chat.article and chat.article.isdigit() else chat.article,
        "title": chat.product or "Товар не определён",
        "vendor_code": chat.seller_article,
        "brand": None,
        "subject": None,
        "description": None,
        "photo_url": None,
        "updated_at": None,
        "dimensions": {"length": None, "width": None, "height": None, "weight": None},
        "characteristics": [],
    }


def chat_order_context(chat: Chat) -> dict[str, Any]:
    try:
        raw = json.loads(chat.raw_json or "{}")
    except (TypeError, ValueError):
        raw = {}
    good_card = raw.get("goodCard") if isinstance(raw, dict) else {}
    if not isinstance(good_card, dict):
        good_card = {}
    return {
        "order_price": good_card.get("price"),
        "currency": good_card.get("priceCurrency") or None,
        "rid": good_card.get("rid"),
        "order_date": good_card.get("date") or good_card.get("orderDate") or good_card.get("createdAt"),
        "need_refund": good_card.get("needRefund"),
    }


def find_raw_value(value: Any, keys: tuple[str, ...], depth: int = 0) -> Any:
    if depth > 5:
        return None
    if isinstance(value, dict):
        for key in keys:
            candidate = value.get(key)
            if candidate not in (None, "", [], {}):
                return candidate
        for candidate in value.values():
            found = find_raw_value(candidate, keys, depth + 1)
            if found not in (None, "", [], {}):
                return found
    elif isinstance(value, list):
        for candidate in value[:30]:
            found = find_raw_value(candidate, keys, depth + 1)
            if found not in (None, "", [], {}):
                return found
    return None


def chat_case_context(chat: Chat) -> dict[str, Any]:
    try:
        raw = json.loads(chat.raw_json or "{}")
    except (TypeError, ValueError):
        raw = {}
    return {
        "return_request_number": find_raw_value(
            raw,
            ("returnRequestNumber", "returnRequestID", "returnRequestId", "returnID", "returnId", "claimId"),
        ),
        "return_status": find_raw_value(raw, ("returnStatus", "claimStatus")),
        "review_status": "Статус не определён" if chat.is_demo else (
            chat.review_status or find_raw_value(raw, ("reviewStatus", "feedbackStatus"))
        ),
        "original_review": find_raw_value(raw, ("originalReviewText", "initialReviewText", "originalFeedbackText")),
        "current_review": find_raw_value(raw, ("currentReviewText", "updatedReviewText", "feedbackText", "reviewText")),
    }


@app.get("/", response_class=HTMLResponse)
def home(request: Request, db: DbSession):
    principal = getattr(request.state, "auth_user", None)
    owner = bool(principal and principal.is_owner)
    show_roster = owner and principal.owner_factor
    directory = cabinet_directory(db, settings.cabinet_directory) if show_roster else []
    request.state.settings_view = bool(
        principal and request.query_params.get("from_workspace") == "1"
        and request.query_params.get("settings") in ("accounts", "ai", "appearance")
        and request.headers.get("sec-fetch-site") == "same-origin"
        and request.headers.get("sec-fetch-dest") == "iframe")
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"app_mode": settings.app_mode, "app_version": APP_VERSION,
                 "static_revision": STATIC_REVISION, "operation_types": OPERATION_LABELS,
                 "operations_access": bool(principal and principal.can("operations")),
                 "owner": owner, "owner_themes": owner,
                 "cabinet_directory": directory, "show_roster": show_roster,
                 "local_integrations": request.url.hostname in {"localhost", "127.0.0.1"},
                 "team_link": owner or bool(principal and owner_user_id(db) is None),
                 "allowed": principal.permissions if principal else ALL_PERMISSIONS,
                 "local_state_scope": f"user-{principal.id}" if principal else "pre-setup"},
    )


def _require_local_auth_request(request: Request) -> None:
    require_own_page(request)


def _public_user(user: User) -> dict[str, Any]:
    return {"id": user.id, "login": user.login, "display_name": user.display_name,
            "role": user.role, "active": user.active}


def _admin_user(db: Session, user: User, owner_id: int | None) -> dict[str, Any]:
    profile = db.get(UserAccessProfile, user.id)
    if user.id == owner_id:
        permissions, source = ALL_PERMISSIONS, "owner"
    elif profile is not None:
        permissions, source = parse_profile(profile.permissions_json), "custom"
    else:
        permissions, source = PRESETS.get(user.role, frozenset()), "preset"
    return {**_public_user(user), "is_owner": user.id == owner_id, "permissions": sorted(permissions),
            "access_source": source, "profile_version": profile.version if profile else 0,
            "second_factor": totp_active(user)
            or (user.id == owner_id and owner_telegram.factor(db, user.id) is not None)}


def _require_manager(request: Request) -> Principal:
    """Administration of employees and shared settings: only the owner with a second step."""
    return require_owner_admin(request)


def _lock_admin_write(request: Request, db: Session) -> Principal:
    """Recheck the session after waiting for another administrator's write."""
    if db.bind is not None and db.bind.dialect.name == "sqlite":
        db.execute(text("BEGIN IMMEDIATE"))
    actor = principal_for_token(db, request.cookies.get(AUTH_COOKIE))
    if not actor or not actor.is_owner or not actor.owner_factor or actor.id != _require_manager(request).id:
        raise HTTPException(403, "Это действие доступно только владельцу CRM")
    return actor


def _require_manager_after_setup(request: Request, db: Session) -> None:
    if _managed_demo() or users_exist(db):
        _require_manager(request)


def _set_auth_cookie(response: JSONResponse, request: Request, token: str) -> None:
    response.set_cookie(AUTH_COOKIE, token, max_age=SESSION_HOURS * 3600,
                        httponly=True, samesite="strict", secure=request.url.scheme == "https", path="/")


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, db: DbSession):
    _require_local_auth_request(request)
    landing = {"operations": "/operations", "users": "/users", "accounts": "/?settings=accounts",
               "security": "/?settings=security", "integrations": "/?settings=integrations",
               "sources": "/?settings=sources"}.get(request.query_params.get("next"), "/")
    if principal_for_token(db, request.cookies.get(AUTH_COOKIE)):
        return RedirectResponse(landing, status_code=303)
    return templates.TemplateResponse(request=request, name="auth.html",
                                      context={"setup_required": not _managed_demo() and not users_exist(db), "landing":landing,
                                               "protected_setup": not settings.demo_mode, "static_revision":STATIC_REVISION})


@app.get("/users", response_class=HTMLResponse)
def users_page(request: Request, db: DbSession):
    _require_local_auth_request(request)
    if not users_exist(db):
        return RedirectResponse("/login", status_code=303)
    principal = getattr(request.state, "auth_user", None)
    if principal is None:
        raise HTTPException(401, "login_required")
    # Employees only see the ownership claim form here; every list and change is an owner API.
    return templates.TemplateResponse(request=request, name="users.html",
                                      context={"manager_name": principal.display_name, "manager_id":principal.id,
                                               "is_owner": principal.is_owner, "owner_factor": principal.owner_factor,
                                               "home": access_landing(principal.permissions, principal.is_owner) or "/",
                                               "static_revision":STATIC_REVISION})


@app.get("/operations", response_class=HTMLResponse)
def operations_page(request: Request):
    if getattr(request.state, "auth_user", None) is None:
        return RedirectResponse("/login?next=operations", status_code=303)
    principal = require_operations_access(request)
    return templates.TemplateResponse(request=request, name="operations.html",
                                     context={"role": principal.role, "owner": principal.is_owner,
                                              "crm_link": "chats" in principal.permissions,
                                              "static_revision": STATIC_REVISION})


@app.get("/api/auth/status")
def auth_status(request: Request, db: DbSession):
    _require_local_auth_request(request)
    return {"setup_required": not _managed_demo() and not users_exist(db),
            "authenticated": principal_for_token(db, request.cookies.get(AUTH_COOKIE)) is not None}


def _check_initial_password(request: Request, login: str, password: str) -> None:
    key = "first:" + (request.client.host if request.client else "unknown")
    if not login_allowed(key):
        raise HTTPException(429, "Слишком много попыток. Попробуйте позже")
    if not check_first_access(sqlite_database_path(settings.database_url), login, password):
        record_login_failure(key)
        raise HTTPException(401, "Неверный логин или пароль")
    clear_login_failures(key)


@app.post("/api/auth/setup", status_code=201)
def setup_first_manager(body: SetupUserBody, request: Request, db: DbSession):
    _require_local_auth_request(request)
    if _managed_demo():
        raise HTTPException(403, "setup_disabled")
    if not settings.demo_mode:
        if users_exist(db):
            raise HTTPException(409, "setup_already_completed")
        db.rollback()
        _check_initial_password(request, body.login, body.first_password or "")
        if body.password == body.first_password or not body.password.strip():
            raise HTTPException(422, "Задайте новый личный пароль")
    try:
        login = normalize_login(body.login)
        salt, password_hash = hash_password(body.password)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    display_name = body.display_name.strip()
    if not display_name:
        raise HTTPException(422, "Укажите имя сотрудника")
    try:
        if db.bind is not None and db.bind.dialect.name == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        if users_exist(db):
            raise HTTPException(409, "setup_already_completed")
        user = User(login=login, display_name=display_name, password_salt=salt,
                    password_hash=password_hash, role="manager", active=True)
        db.add(user)
        db.flush()
        # The first account of a new installation is the owner; it still has to add a second step before administering.
        db.add(CrmOwner(singleton=1, user_id=user.id, claimed_via="first_setup", claimed_at=utcnow()))
        token = issue_session(db, user)
        db.add(UserAccessEvent(actor_user_id=user.id, subject_user_id=user.id, action="setup"))
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "setup_already_completed") from exc
    except Exception:
        db.rollback()
        raise
    if not settings.demo_mode:
        try:
            credential_path(sqlite_database_path(settings.database_url)).unlink(missing_ok=True)
        except OSError:
            logger.warning("Одноразовый пароль недействителен, но его файл не удалось убрать")
    response = JSONResponse({"ok": True, "user": {**_public_user(user), "is_owner": True,
                                                  "permissions": sorted(ALL_PERMISSIONS)}}, status_code=201)
    _set_auth_cookie(response, request, token)
    return response


@app.post("/api/auth/login")
def login_user(body: LoginUserBody, request: Request, db: DbSession):
    _require_local_auth_request(request)
    if not settings.demo_mode and not users_exist(db):
        _check_initial_password(request, body.login, body.password)
        return {"set_password": True}
    client_key = request.client.host if request.client else "unknown"
    if not login_allowed(client_key):
        raise HTTPException(429, "Слишком много попыток. Попробуйте позже")
    try:
        login = normalize_login(body.login)
    except ValueError:
        login = ""
    two_factor.lock_write(db)
    user = db.scalar(select(User).where(User.login == login).with_for_update()) if login else None
    if user is None or not user.active or not verify_password(body.password, user.password_salt, user.password_hash):
        record_login_failure(client_key)
        raise HTTPException(401, "Неверный логин или пароль")
    owner = owner_user_id(db) == user.id
    totp = two_factor._read(user).get("state") == "active"
    telegram = owner and owner_telegram.factor(db, user.id) is not None
    attempt = request.cookies.get(_LOGIN_ATTEMPT_COOKIE, "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", attempt):
        attempt = ""
    attempt_hash = hashlib.sha256(attempt.encode("ascii")).hexdigest()
    if (totp or telegram) and not body.code:
        clear_login_failures(client_key)
        if telegram and not attempt:
            attempt = secrets.token_urlsafe(32)
            attempt_hash = hashlib.sha256(attempt.encode("ascii")).hexdigest()
        challenge = owner_telegram.open_challenge_view(db, user.id, "login", attempt_hash) if telegram else None
        if telegram and challenge is None:
            try:
                issued = owner_telegram.issue(db, user, "login", session_hash=attempt_hash)
            except HTTPException as exc:
                if exc.status_code != 429:
                    raise
                # Sending is paused, but an already delivered, unexpired code still works.
                previous = owner_telegram.open_challenge_view(db, user.id, "login", attempt_hash, fresh=False) or {}
                challenge = {**previous, "delivery": "rate_limited", **exc.detail}
            else:
                db.commit()  # The Bot API call runs without the SQLite write lock.
                result = owner_telegram.deliver(issued)
                two_factor.lock_write(db)
                owner_telegram.record_delivery(db, issued, result)
                challenge = owner_telegram.delivery_view(issued, result)
        db.commit()
        methods = (["telegram"] if telegram else []) + (["totp"] if totp else []) + ["recovery"]
        response = JSONResponse({"detail": "second_factor_required", "methods": methods, "challenge": challenge},
                                status_code=401)
        if telegram:
            response.set_cookie(_LOGIN_ATTEMPT_COOKIE, attempt, max_age=int(owner_telegram.CODE_TTL.total_seconds()),
                                httponly=True, samesite="strict", secure=request.url.scheme == "https",
                                path="/api/auth/login")
        return response
    if totp or telegram:
        owner_telegram.verify_second_step(db, user, body.code, body.challenge_id, "login", owner=owner,
                                          session_hash=attempt_hash)
    clear_login_failures(client_key)
    token = issue_session(db, user)
    db.add(UserAccessEvent(actor_user_id=user.id, subject_user_id=user.id, action="login"))
    db.commit()
    is_owner, permissions, _source, _factor = resolve_access(db, user)
    response = JSONResponse({"ok": True, "user": {**_public_user(user), "is_owner": is_owner,
                                                  "permissions": sorted(permissions)}})
    _set_auth_cookie(response, request, token)
    response.delete_cookie(_LOGIN_ATTEMPT_COOKIE, path="/api/auth/login")
    return response


@app.get("/api/auth/2fa")
def second_factor_status(request: Request, db: DbSession):
    _require_local_auth_request(request)
    return two_factor.manage(db, request, "status")


@app.post("/api/auth/2fa/start")
def start_second_factor(body: VerifyIdentityBody, request: Request, db: DbSession):
    _require_local_auth_request(request)
    principal = getattr(request.state, "auth_user", None)
    if principal is not None and principal.is_owner and owner_telegram.factor(db, principal.id) is not None:
        # Adding another way into the owner account needs the owner's current step, not the password alone.
        if not body.owner_code:
            raise HTTPException(401, "current_factor_required")
        two_factor.lock_write(db)
        user = db.get(User, principal.id)
        session_hash = hashlib.sha256((request.cookies.get(AUTH_COOKIE) or "").encode("utf-8")).hexdigest()
        owner_telegram.verify_second_step(db, user, body.owner_code, body.challenge_id, "reauth",
                                          owner=True, session_hash=session_hash)
        db.commit()
    return two_factor.manage(db, request, "start", body.password)


@app.post("/api/auth/2fa/confirm")
def confirm_second_factor(body: FactorCodeBody, request: Request, db: DbSession):
    _require_local_auth_request(request)
    return two_factor.manage(db, request, "confirm", body.password, body.code)


@app.post("/api/auth/2fa/disable")
def disable_second_factor(body: FactorCodeBody, request: Request, db: DbSession):
    _require_local_auth_request(request)
    return two_factor.manage(db, request, "disable", body.password, body.code)


@app.post("/api/auth/logout")
def logout_user(request: Request, db: DbSession):
    _require_local_auth_request(request)
    token = request.cookies.get(AUTH_COOKIE)
    principal = principal_for_token(db, token)
    if principal and request.headers.get("x-crm-user", str(principal.id)) != str(principal.id):
        raise HTTPException(401, "login_required")
    if principal:
        db.add(UserAccessEvent(actor_user_id=principal.id, subject_user_id=principal.id, action="logout"))
    revoke_token(db, token)
    db.commit()
    response = JSONResponse({"ok": True})
    response.delete_cookie(AUTH_COOKIE, path="/")
    return response


@app.get("/api/auth/me")
def current_user(request: Request, db: DbSession):
    if not _managed_demo() and not users_exist(db):
        return {"setup_required": True, "user": None}
    principal = getattr(request.state, "auth_user", None)
    if principal is None:
        raise HTTPException(401, "login_required")
    return {"setup_required": False, "user": principal.public(),
            "owner_claim_available": owner_user_id(db) is None}


class PersonalCabinets(BaseModel):
    visible_account_ids: list[Annotated[str, StringConstraints(min_length=1, max_length=100)]] | None


@app.get("/api/auth/cabinets")
@app.put("/api/auth/cabinets")
def personal_cabinets(request: Request, db: DbSession, body: PersonalCabinets | None = None):
    """A personal default view, never an access-control list."""
    _require_local_auth_request(request)
    actor = getattr(request.state, "auth_user", None)
    if actor is None:
        raise HTTPException(401, "login_required")
    user = db.get(User, actor.id)
    if not user or not user.active or not ({"chats", "questions", "reviews", "returns", "orders"} & actor.permissions):
        raise HTTPException(403, "Нет доступа")
    accounts = [{"id": key, "name": name} for key, name in db.execute(
        select(Account.id, Account.name).where(Account.enabled.is_(True)).order_by(Account.name, Account.id))]
    allowed = {row["id"] for row in accounts}
    if request.method == "PUT":
        if not body:
            raise HTTPException(422, "Укажите список ИП")
        ids = body.visible_account_ids
        if ids is not None and (not ids or not set(ids) <= allowed or len(set(ids)) != len(ids)):
            raise HTTPException(422, "Выберите хотя бы один подключённый ИП без повторов")
        user.visible_accounts_json = json.dumps(ids, ensure_ascii=False, separators=(",", ":"))
        db.commit()
    saved = json.loads(user.visible_accounts_json or "null")
    visible = [key for key in saved if key in allowed] if isinstance(saved, list) else None
    return {"accounts": accounts, "visible_account_ids": visible or None}


@app.get("/api/auth/users")
def list_local_users(request: Request, db: DbSession):
    _require_manager(request)
    owner_id = owner_user_id(db)
    return {"users": [_admin_user(db, row, owner_id) for row in db.scalars(select(User).order_by(User.id)).all()],
            "catalog": access_catalog(), "owner_id": owner_id}


def _grant(values: list[str]) -> frozenset[str]:
    try:
        return validate_grant(values)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def _require_pult_manager(request: Request) -> Principal:
    return _require_manager(request)


def _lock_pult_write(request: Request, db: Session) -> Principal:
    return _lock_admin_write(request, db)


@app.get("/api/auth/users/{user_id}/pult-permissions")
def read_pult_permissions(user_id: int, request: Request, db: DbSession):
    _require_pult_manager(request)
    if db.get(User, user_id) is None:
        raise HTTPException(404, "Сотрудник не найден.")
    return {"granted": sorted(grants_for(db, user_id))}


@app.put("/api/auth/users/{user_id}/pult-permissions")
def save_pult_permissions(user_id: int, body: GrantUpdate, request: Request, db: DbSession):
    _require_local_auth_request(request)
    _require_pult_manager(request)
    manager = _lock_pult_write(request, db)
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, "Сотрудник не найден.")
    if not user.active or user.role != "employee":
        raise HTTPException(409, "Выберите активную учётную запись сотрудника.")
    if "analytics.export" in body.granted and "analytics.view" not in body.granted:
        raise HTTPException(422, "Для выгрузки нужен доступ к просмотру аналитики.")
    current = grants_for(db, user_id)
    if current != body.expected:
        raise HTTPException(409, "Права уже изменились. Откройте настройки заново.")
    for grant in current - body.granted:
        db.delete(db.get(UserPultGrant, (user_id, grant)))
    for grant in body.granted - current:
        db.add(UserPultGrant(user_id=user_id, capability=grant))
    for grant in sorted(current ^ body.granted):
        prefix = "grant" if grant in body.granted else "revoke"
        db.add(UserAccessEvent(actor_user_id=manager.id, subject_user_id=user_id, action=f"{prefix}:{grant}"))
    db.commit()
    return {"granted": sorted(body.granted)}


@app.post("/api/auth/users", status_code=201)
def create_local_user(body: CreateUserBody, request: Request, db: DbSession):
    _require_local_auth_request(request)
    _require_manager(request)
    try:
        login = normalize_login(body.login)
        salt, password_hash = hash_password(body.password)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    display_name = body.display_name.strip()
    if not display_name:
        raise HTTPException(422, "Укажите имя сотрудника")
    if not body.password.strip():
        raise HTTPException(422, "Укажите пароль")
    granted = _grant(body.permissions) if body.permissions is not None else None
    manager = _lock_admin_write(request, db)
    user = User(login=login, display_name=display_name, password_salt=salt,
                password_hash=password_hash, role=body.role, active=True)
    db.add(user)
    try:
        db.flush()
        if granted is not None:
            db.add(UserAccessProfile(user_id=user.id, permissions_json=dump_profile(granted), version=1,
                                     updated_by=manager.id, updated_at=utcnow()))
        db.add(UserAccessEvent(actor_user_id=manager.id, subject_user_id=user.id, action="create"))
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "login_already_exists") from exc
    return _admin_user(db, user, owner_user_id(db))


@app.patch("/api/auth/users/{user_id}")
def edit_local_user(user_id: int, body: EditUserBody, request: Request, db: DbSession):
    _require_local_auth_request(request)
    _require_manager(request)
    fields = body.model_dump(exclude_unset=True)
    fields.pop("profile_version", None)
    current_password = fields.pop("current_password", None)
    if not fields:
        raise HTTPException(422, "Нет изменений")
    if ("role" in fields and fields["role"] is None) or ("active" in fields and fields["active"] is None):
        raise HTTPException(422, "Роль и активность нельзя очистить")
    granted = _grant(fields["permissions"]) if fields.get("permissions") is not None else None
    manager = _lock_admin_write(request, db)
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, "user_not_found")
    owner_id = owner_user_id(db)
    if user.id == owner_id:
        # The owner's account is never switched off, re-roled or re-scoped from this form.
        if {"role", "active", "permissions"} & fields.keys():
            raise HTTPException(409, "Права и статус владельца CRM не меняются. Для смены владельца нужен код передачи с сервера")
        if "password" in fields and (not current_password or not verify_password(
                current_password, user.password_salt, user.password_hash)):
            raise HTTPException(401, "Для смены своего пароля введите текущий пароль")
    profile = db.get(UserAccessProfile, user.id)
    if "permissions" in fields and body.profile_version is not None and body.profile_version != (
            profile.version if profile else 0):
        raise HTTPException(409, "Права уже изменили в другом окне. Обновите список")
    previous = (user.role, user.active, user.display_name, profile.permissions_json if profile else None)
    if "display_name" in fields:
        value = (fields["display_name"] or "").strip()
        if not value:
            raise HTTPException(422, "Укажите имя сотрудника")
        user.display_name = value
    if "role" in fields or "active" in fields:
        user.role, user.active = fields.get("role", user.role), fields.get("active", user.active)
    if "permissions" in fields:
        if granted is None:
            if profile is not None:
                db.delete(profile)
        elif profile is None:
            db.add(UserAccessProfile(user_id=user.id, permissions_json=dump_profile(granted), version=1,
                                     updated_by=manager.id, updated_at=utcnow()))
        elif profile.permissions_json != dump_profile(granted):
            profile.permissions_json, profile.version = dump_profile(granted), profile.version + 1
            profile.updated_by, profile.updated_at = manager.id, utcnow()
    if "password" in fields:
        if not (fields["password"] or "").strip():
            raise HTTPException(422, "Пароль нельзя очистить")
        user.password_salt, user.password_hash = hash_password(fields["password"])
    if "password" in fields or user.role != previous[0] or fields.get("active") is False:
        two_factor.discard_pending(user)
        keep = hashlib.sha256((request.cookies.get(AUTH_COOKIE) or "").encode("utf-8")).hexdigest() \
            if user.id == manager.id else None
        for session in db.scalars(select(UserSession).where(
            UserSession.user_id == user_id, UserSession.revoked_at.is_(None))):
            if session.token_hash != keep:
                session.revoked_at = datetime.now(timezone.utc)
    user.updated_at = datetime.now(timezone.utc)
    actions = []
    if user.role != previous[0]:
        actions.append("role_change")
    if user.active != previous[1]:
        actions.append("enable" if user.active else "disable")
    if user.display_name != previous[2]:
        actions.append("rename")
    if "password" in fields:
        actions.append("password_change")
    if "permissions" in fields:
        after = dump_profile(granted) if granted is not None else None
        if after != previous[3]:
            actions.append("access_reset" if granted is None else "access_change")
    db.add_all(UserAccessEvent(actor_user_id=manager.id, subject_user_id=user.id, action=action) for action in actions)
    db.commit()
    return _admin_user(db, user, owner_id)


@app.get("/api/health")
def health(db: DbSession):
    if _managed_demo() and db.scalar(select(User.id).where(User.active.is_(True)).limit(1)) is None:
        raise HTTPException(503, "demo_unavailable")
    return {
        "ok": True,
        "version": APP_VERSION,
        "mode": "demo" if settings.demo_mode else "live",
        "accounts": db.scalar(select(func.count(Account.id))),
        "capabilities": {
            "message_mode": settings.message_mode,
            "can_send_messages": settings.can_send_messages,
            "return_actions_enabled": not settings.demo_mode and settings.allow_return_actions,
        },
    }


@app.get("/api/accounts")
def list_accounts(db: DbSession, request: Request, include_read_marks: bool = True, watch: str = ""):
    principal = getattr(request.state, "auth_user", None)
    if principal is None or READ_ONLY not in principal.permissions:
        watch_state.mark_watched(watch_state.parse_watch(watch))
    # Share the account summary across tabs polling for the same reader.
    payload = response_cache.ttl_cached(db, ("accounts", include_read_marks, db.info.get("reader_id")), 1.0,
                                        lambda: _accounts_payload(db, include_read_marks))
    if principal is None or principal.is_owner:
        return payload
    accounts = []
    for original in payload["accounts"]:
        item = dict(original)
        if "saved_read_counts" in item:
            item["saved_read_counts"] = visible_read_counts(principal, item["saved_read_counts"])
        item["case_sources"] = [row for row in item["case_sources"] if source_visible(principal, row["source"])]
        item["case_error"] = " · ".join(
            f'{row["label"]}: {row["last_error"]}' for row in item["case_sources"] if row["last_error"]
        ) or None
        if not principal.can("operations"):
            item.pop("internal_bridge", None)
        item["can_send_messages"] = item["can_send_messages"] and principal.can("chats.send") and not principal.can(READ_ONLY)
        item["return_actions_enabled"] = item["return_actions_enabled"] and principal.can("returns.decide") and not principal.can(READ_ONLY)
        accounts.append(item)
    return {"accounts": accounts}


def _accounts_payload(db: Session, include_read_marks: bool):
    accounts = db.scalars(select(Account).where(Account.enabled.is_(True))    .order_by(Account.name)).all()
    ids = [account.id for account in accounts]
    read_counts = saved_read_counts(db, ids) if include_read_marks else {}
    chat_counts = saved_chat_counts(db, ids, include_demo=settings.demo_mode)
    incoming = buyer_message_watermarks(db, ids, include_demo=settings.demo_mode)
    result = []
    for account in accounts:
        item = account_payload(db, account)
        if include_read_marks:
            item["saved_read_counts"] = read_counts[account.id]
        binding = db.scalar(select(InternalWbAccountBinding).where(InternalWbAccountBinding.account_id == account.id))
        observation_count = db.scalar(
            select(func.count(InternalWbObservation.id)).where(InternalWbObservation.account_id == account.id)
        ) or 0
        last_observation = db.scalar(
            select(func.max(InternalWbObservation.observed_at)).where(InternalWbObservation.account_id == account.id)
        )
        unknown_schema_count = db.scalar(
            select(func.count(func.distinct(InternalWbObservation.host + "|" + InternalWbObservation.path))).where(
                InternalWbObservation.account_id == account.id,
                InternalWbObservation.source_key == "discovery",
            )
        ) or 0
        reg = db.get(CabinetRegistration, account.id)
        configured_profile = reg.adspower_profile_id if reg else getattr(settings, "adspower_profile_" + account.id, "")
        paired = binding is not None and (reg is None or current_browser_profile(reg, binding.supplier_id))
        item["internal_bridge"] = {
            "enabled": settings.enable_internal_wb_capture,
            "discovery": settings.internal_wb_discovery,
            "adspower_profile_configured": bool((configured_profile or "").strip()),
            "paired": paired,
            "supplier_id": binding.supplier_id if paired else None,
            "last_seen_at": iso(binding.last_seen_at) if binding else None,
            "last_observation_at": iso(last_observation),
            "observation_count": int(observation_count),
            "unknown_schema_count": int(unknown_schema_count),
            "retention_days": settings.internal_wb_raw_retention_days,
        }
        item["chat_count"], item["unread_count"] = chat_counts[account.id]
        item["incoming_revision"] = incoming.get(account.id, "")
        item["data_revision"] = account_data_revision(db, account.id)
        item["sync_age_seconds"] = _age_seconds(account.last_sync_at)
        source_states = db.scalars(
            select(SyncState).where(SyncState.account_id == account.id).order_by(SyncState.source)
        ).all()
        source_labels = {
            "chat_snapshot": "Chat API",
            "products": "Товары и цены",
            "catalog": "Каталог товаров",
            "feedbacks": "Отзывы",
            "questions": "Вопросы",
            "orders": "Заказы",
            "returns": "Свежие возвраты",
            "return_history": "История возвратов",
        }
        state_by_source = {source.source: source for source in source_states}
        item["case_sources"] = [
            {
                "source": name,
                "label": label,
                "status": state_by_source[name].status if name in state_by_source else "pending",
                "last_sync_at": iso(state_by_source[name].last_sync_at) if name in state_by_source else None,
                "last_error": state_by_source[name].last_error if name in state_by_source else None,
            }
            for name, label in source_labels.items()
        ]
        source_errors = [
            f"{source_labels.get(source.source, source.source)}: {source.last_error}"
            for source in source_states
            if source.last_error
        ]
        item["case_error"] = " · ".join(source_errors) or None
        result.append(item)
    return {"accounts": result}


@app.get("/api/source-status")
def get_source_status(request: Request, db: DbSession):
    principal = getattr(request.state, "auth_user", None)
    payload = source_panel(
        db, settings, manager=bool(principal and principal.can("sources.retry")),
        busy_chats={key for key, lock in sync_locks.items() if lock.locked()},
        busy_cases={key for key, lock in case_sync_locks.items() if lock.locked()},
    )
    if principal is None or principal.is_owner:
        return payload
    accounts = []
    for original in payload["accounts"]:
        item = dict(original)
        item["sources"] = [row for row in item["sources"] if source_visible(principal, row["id"])]
        if not principal.can("operations"):
            for key in ("token_configured", "token_stored", "token_state", "sid_confirmed"):
                item.pop(key, None)
        accounts.append(item)
    return {"accounts": accounts}


@app.post("/api/source-status/{account_id}/{source}/retry")
async def retry_source(account_id: str, source: str, request: Request, db: DbSession):
    _require_local_auth_request(request)
    principal = getattr(request.state, "auth_user", None)
    if principal is None or not principal.can("sources.retry"):
        raise HTTPException(403, "Повтор источника доступен по праву «Ручной повтор загрузки из WB»")
    if source not in OFFICIAL_READ_SOURCES:
        raise HTTPException(409, "Этот источник нельзя запрашивать вручную")
    db.rollback()  # No SQLite read transaction while the official API is pending.
    lock = (sync_locks if source == "chat_snapshot" else case_sync_locks).setdefault(account_id, asyncio.Lock())
    if lock.locked():
        raise HTTPException(409, "Источник этого кабинета уже обновляется")
    async with lock:
        account = db.get(Account, account_id)
        if account is None:
            raise HTTPException(404, "Кабинет не найден")
        state = db.scalar(select(SyncState).where(
            SyncState.account_id == account_id, SyncState.source == source))
        latest_log = db.scalar(select(SyncLog).where(SyncLog.account_id == account_id)
                               .order_by(SyncLog.started_at.desc(), SyncLog.id.desc()).limit(1)) if source == "chat_snapshot" else None
        attempt_at = (latest_log.finished_at or latest_log.started_at) if latest_log else None
        error = account.last_error if source == "chat_snapshot" else None
        allowed, reason, _retry_at = retry_gate(
            db, settings, account, source, manager=True, state=state,
            attempt_at=attempt_at, error=error,
        )
        if not allowed:
            raise HTTPException(409, reason or "Повтор этого источника сейчас недоступен")
        db.rollback()
        try:
            if source == "chat_snapshot":
                result = await asyncio.to_thread(run_sync_in_worker, account_id)
            else:
                result = await asyncio.to_thread(run_source_in_worker, account_id, source)
        except WBQuotaWait:
            raise
        except Exception as exc:
            logger.exception("Ошибка ручного повтора источника %s/%s", account_id, source)
            raise HTTPException(502, "Источник не удалось обновить; последние сохранённые данные доступны") from exc
    return {"account_id": account_id, "source": source, "result": result}


def _require_local_settings_request(request: Request) -> None:
    # Tokens and cabinet registration stay on the machine itself (on a server: through an SSH tunnel).
    require_own_page(request, check_client=False, local_scheme="http", allow_public=False,
                     hosts={"127.0.0.1", "localhost"})


@app.get("/api/local-settings/cabinets/{account_id}/write-permissions")
def get_cabinet_write_permissions(account_id: str, request: Request, db: DbSession):
    _require_local_settings_request(request)
    _require_manager(request)
    if not settings.public_origin:
        raise HTTPException(409, "Раздельные разрешения доступны только в серверном режиме")
    if not is_enabled_account(db, account_id, settings.active_account_ids):
        raise HTTPException(404, "Кабинет не найден или отключён")
    rows = db.scalars(select(CabinetWritePermission).where(CabinetWritePermission.account_id == account_id)).all()
    enabled = {row.kind: row.enabled for row in rows}
    global_enabled = {"chat": settings.allow_send_messages, "review": settings.allow_review_answers,
                      "question": settings.allow_question_answers, "return": settings.allow_return_actions}
    return {"account_id": account_id, "permissions": {kind: enabled.get(kind, False) for kind in WRITE_KINDS},
            "global_enabled": global_enabled}


@app.put("/api/local-settings/cabinets/{account_id}/write-permissions/{kind}")
def set_cabinet_write_permission(account_id: str, kind: WriteKind, body: CabinetWritePermissionBody,
                                 request: Request, db: DbSession):
    _require_local_settings_request(request)
    actor = _lock_admin_write(request, db)
    if not settings.public_origin:
        raise HTTPException(409, "Раздельные разрешения доступны только в серверном режиме")
    if not is_enabled_account(db, account_id, settings.active_account_ids):
        raise HTTPException(404, "Кабинет не найден или отключён")
    activation = db.get(CabinetReadActivation, account_id)
    if activation and activation.enabled and body.enabled:
        raise HTTPException(409, "Кабинет подключён только для чтения")
    row = db.get(CabinetWritePermission, (account_id, kind))
    if bool(row and row.enabled) != body.expected_enabled:
        raise HTTPException(409, "Разрешение изменилось. Обновите настройки и проверьте его заново")
    if row is None:
        row = CabinetWritePermission(account_id=account_id, kind=kind, enabled=False)
        db.add(row)
    changed = row.enabled != body.enabled
    if changed:
        row.enabled = body.enabled
        row.updated_at = utcnow()
        db.add(CabinetWritePermissionEvent(account_id=account_id, kind=kind,
                                          enabled=body.enabled, actor_user_id=actor.id))
    db.commit()
    return {"account_id": account_id, "kind": kind, "enabled": body.enabled, "changed": changed}


@app.get("/api/local-settings/api-tokens")
def local_api_token_status(request: Request, db: DbSession):
    _require_local_settings_request(request)
    principal = getattr(request.state, "auth_user", None)
    manager = bool(principal and principal.is_owner and principal.owner_factor)
    scope = enabled_account_filter(settings.active_account_ids)
    if manager:
        scope = scope | Account.id.in_(LEGACY_ACCOUNT_IDS)
    accounts = db.scalars(select(Account).where(scope).order_by(Account.name)).all()
    ids = [row.id for row in accounts]
    paired = dict(db.execute(select(InternalWbAccountBinding.account_id, InternalWbAccountBinding.supplier_id)
                             .where(InternalWbAccountBinding.account_id.in_(ids))).all())
    registered = {row.account_id: row for row in db.scalars(select(CabinetRegistration).where(CabinetRegistration.account_id.in_(ids)))}
    success = dict(db.execute(select(SyncState.account_id, func.max(SyncState.last_success_at)).where(
        SyncState.account_id.in_(ids), SyncState.source.in_(OFFICIAL_READ_SOURCES),
    ).group_by(SyncState.account_id)).all())
    chats = dict(db.execute(select(SyncLog.account_id, func.max(SyncLog.finished_at)).where(
        SyncLog.account_id.in_(ids), SyncLog.status == "success",
    ).group_by(SyncLog.account_id)).all())
    result = []
    for row in accounts:
        latest = max((value for value in (success.get(row.id), chats.get(row.id)) if value), default=None)
        credential = official_credential(db, settings, row.id)
        try:
            sid_confirmed = bool(official_supplier_id(db, row.id))
        except TokenIdentityError:
            sid_confirmed = False
        item = {"id": row.id, "name": row.name, "configured": bool(credential.token),
                       "enabled": row.enabled, "legacy": row.id in LEGACY_ACCOUNT_IDS,
                       "read_sid_confirmed": sid_confirmed,
                       "token_type": wb_token_tier(credential.token) if credential.token else None,
                       "token_managed_by_environment": bool(environment_token(settings, row.id)),
                       "token_state": credential.state, "token_stored": credential.stored,
                       "token_sid_registered": row.id in registered, "adspower_paired": row.id in paired,
                       "api_status": row.status, "last_sync_at": iso(row.last_sync_at), "api_last_success_at": iso(latest)}
        if manager:
            activation = db.get(CabinetReadActivation, row.id)
            item["read_only_activation"] = bool(activation and activation.enabled)
            item["can_toggle_reading"] = bool(
                not settings.demo_mode and row.id in LEGACY_ACCOUNT_IDS and row.id not in settings.active_account_ids
                and (item["read_only_activation"] or (not row.enabled and credential.token and sid_confirmed))
            )
        reg = registered.get(row.id)
        if reg:
            item["adspower_profile_configured"] = bool(reg.adspower_profile_id)
            item["adspower_paired"] = current_browser_profile(reg, paired.get(row.id))
            if manager:
                item.update(_profile_view(reg, row.name))
        else:
            item["adspower_profile_configured"] = bool(getattr(settings, "adspower_profile_" + row.id, ""))
        result.append(item)
    return {"accounts": result, "can_register": manager, "can_manage_tokens": manager or not users_exist(db),
            "can_manage_write_permissions": manager and bool(settings.public_origin)}


def _token_settings_account(db: Session, account_id: str, request: Request):
    if is_enabled_account(db, account_id, settings.active_account_ids):
        return
    principal = getattr(request.state, "auth_user", None)
    manager = bool(principal and principal.is_owner and principal.owner_factor)
    if manager and account_id in LEGACY_ACCOUNT_IDS and db.get(Account, account_id) is not None:
        return
    raise HTTPException(404, "account_not_active")


def _check_sid_owner(db: Session, account_id: str, supplier_id: str):
    if other_supplier_owner(db, account_id, supplier_id):
        raise HTTPException(409, "supplier_id_in_use")
    # Older API-only cabinets can already own this seller before browser pairing.
    for seed in LEGACY_ACCOUNT_IDS:
        if seed == account_id:
            continue
        try:
            owners = legacy_token_owners(settings, seed)
        except (OSError, TokenStoreError):
            raise HTTPException(409, "token_ownership_unavailable") from None
        if supplier_id in owners:
            raise HTTPException(409, "supplier_id_in_use")


@app.post("/api/local-settings/cabinets")
def register_cabinet(body: RegisterCabinetBody, request: Request, db: DbSession):
    _require_local_settings_request(request)
    manager = _require_manager(request)
    sid = str(body.supplier_id)
    account_id = body.existing_account_id or registered_account_id(body.supplier_id)
    reserve_registry_write(db)
    _check_sid_owner(db, account_id, sid)
    row = db.get(Account, account_id)
    if body.existing_account_id:
        if row is None or row.name != body.name:
            raise HTTPException(409, "existing_account_changed")
        try:
            current = official_supplier_id(db, account_id)
            owners = legacy_token_owners(settings, account_id)
        except TokenIdentityError:
            raise HTTPException(409, "supplier_id_in_use") from None
        except (OSError, TokenStoreError):
            raise HTTPException(409, "token_ownership_unavailable") from None
        if (current and current != sid) or owners - {sid}:
            raise HTTPException(409, "supplier_id_in_use")
        if not current:
            db.add(CabinetReadBinding(account_id=account_id, supplier_id=sid, registered_by=manager.id))
            db.commit()
        return {"account_id": row.id, "name": row.name, "created": not current,
                "configured": bool(official_credential(db, settings, row.id).token)}
    if row is not None:
        reg = db.get(CabinetRegistration, account_id)
        if not reg or reg.supplier_id != sid or row.name != body.name:
            raise HTTPException(409, "supplier_id_in_use")
        if not row.enabled:
            raise HTTPException(409, "account_disabled")
        return {"account_id": row.id, "name": row.name, "created": False, "configured": bool(official_credential(db, settings, row.id).token)}
    if any(name.casefold() == body.name.casefold() for name in db.scalars(select(Account.name))):
        raise HTTPException(409, "cabinet_name_in_use")
    row = Account(id=account_id, name=body.name, enabled=True, token_env="", status="not_configured")
    db.add(row)
    db.flush()
    db.add(CabinetRegistration(account_id=row.id, supplier_id=sid, registered_by=manager.id))
    db.commit()
    return {"account_id": row.id, "name": row.name, "created": True, "configured": bool(official_credential(db, settings, row.id).token)}


def _profile_view(registration: CabinetRegistration, name: str):
    return {"adspower_profile_id": registration.adspower_profile_id or "",
            "adspower_profile_configured": bool(registration.adspower_profile_id),
            "adspower_entity_name": registration.adspower_entity_name or name,
            "adspower_profile_version": registration.adspower_profile_version}


@app.put("/api/local-settings/cabinets/{account_id}/reading")
def set_cabinet_reading(account_id: str, body: CabinetReadingBody, request: Request, db: DbSession):
    _require_local_settings_request(request)
    actor = _lock_admin_write(request, db)
    if settings.demo_mode or account_id not in LEGACY_ACCOUNT_IDS or account_id in settings.active_account_ids:
        raise HTTPException(409, "cabinet_reading_managed")
    account = db.get(Account, account_id)
    if not account:
        raise HTTPException(404, "account_not_found")
    activation = db.get(CabinetReadActivation, account_id)
    if bool(activation and activation.enabled) != body.expected_enabled or account.enabled != body.expected_enabled:
        raise HTTPException(409, "cabinet_reading_changed")
    if body.enabled:
        if not official_credential(db, settings, account_id).token:
            raise HTTPException(409, "cabinet_credentials_required")
        sid = official_supplier_id(db, account_id)
        _check_sid_owner(db, account_id, sid)
        if db.scalar(select(CabinetWritePermission.account_id).where(
            CabinetWritePermission.account_id == account_id, CabinetWritePermission.enabled.is_(True)
        )):
            raise HTTPException(409, "cabinet_writes_enabled")
        if not db.get(CabinetReadBinding, account_id):
            db.add(CabinetReadBinding(account_id=account_id, supplier_id=sid, registered_by=actor.id))
        begin_read_coverage(db, account_id)
    if activation is None:
        activation = CabinetReadActivation(account_id=account_id)
        db.add(activation)
    activation.enabled = account.enabled = body.enabled
    activation.updated_by, activation.updated_at = actor.id, utcnow()
    db.commit()
    return {"account_id": account_id, "enabled": body.enabled}


@app.put("/api/local-settings/cabinets/{account_id}/adspower")
def set_cabinet_profile(account_id: str, body: CabinetProfileBody, request: Request, db: DbSession):
    _require_local_settings_request(request)
    _require_manager(request)
    reserve_registry_write(db)
    row, reg = db.get(Account, account_id), db.get(CabinetRegistration, account_id)
    if not row or not row.enabled or not reg:
        raise HTTPException(404, "account_not_active")
    profile = body.profile_id or None
    entity = body.entity_name if profile and body.entity_name and body.entity_name != row.name else None
    if (profile, entity) == (reg.adspower_profile_id, reg.adspower_entity_name):
        return _profile_view(reg, row.name)
    if body.version != reg.adspower_profile_version:
        raise HTTPException(409, "profile_config_changed")
    if profile:
        used = db.scalar(select(CabinetRegistration.account_id).where(CabinetRegistration.account_id != account_id,
                         CabinetRegistration.adspower_profile_id == profile))
        preset = (settings.adspower_profile_zhelezoglo, settings.adspower_profile_darashina, settings.adspower_profile_pobeda)
        if used or any(x.strip().casefold() == profile.casefold() for x in preset):
            raise HTTPException(409, "profile_id_in_use")
    reg.adspower_profile_id, reg.adspower_entity_name = profile, entity
    reg.adspower_profile_version += 1
    reg.confirmed_profile_version = None
    binding_id = select(InternalWbAccountBinding.id).where(InternalWbAccountBinding.account_id == account_id)
    db.execute(update(InternalWbBridgeSession).where(
        InternalWbBridgeSession.binding_id.in_(binding_id),
        InternalWbBridgeSession.invalidated_at.is_(None),
    ).values(invalidated_at=utcnow()).execution_options(synchronize_session=False))
    db.commit()
    return _profile_view(reg, row.name)


@app.post("/api/local-settings/api-tokens")
def update_local_api_token(body: LocalApiTokenBody, request: Request, db: DbSession):
    _require_local_settings_request(request)
    _require_manager_after_setup(request, db)
    reserve_registry_write(db)
    _token_settings_account(db, body.account_id, request)
    if environment_token(settings, body.account_id):
        raise HTTPException(409, "token_managed_by_environment")
    try:
        if wb_quota_tier(body.token) == "test":
            raise TokenIdentityError("wb_token_sandbox_only")
        supplier_id = declared_seller_id(body.token)
        expected = official_supplier_id(db, body.account_id)
        if expected and supplier_id != expected:
            raise TokenIdentityError("wb_token_other_cabinet")
    except TokenIdentityError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _check_sid_owner(db, body.account_id, supplier_id)
    if not expected:
        raise HTTPException(409, "supplier_binding_required")
    paired_sid = db.scalar(select(InternalWbAccountBinding.supplier_id).where(InternalWbAccountBinding.account_id == body.account_id))
    reg = db.get(CabinetRegistration, body.account_id)
    paired = current_browser_profile(reg, paired_sid) if reg else bool(paired_sid)
    try:
        save_token(body.account_id, body.token)
    except TokenStoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    account = db.get(Account, body.account_id)
    if account is not None and not settings.demo_mode:
        # A new token can fix 401/403, but it does not waive WB's 429 pause.
        if wb_http_status(account.last_error) != 429:
            account.status = "ready"
            account.last_error = None
    source_states = db.scalars(select(SyncState).where(
        SyncState.account_id == body.account_id,
    )).all()
    for source_state in source_states:
        if wb_http_status(source_state.last_error) in (401, 403):
            source_state.status = "idle"
            source_state.last_sync_at = None
            source_state.last_error = None
    if account is not None or source_states:
        db.commit()
    return {"ok": True, "account_id": body.account_id, "configured": True, "cabinet_verified": bool(expected),
            "verification_source": "adspower" if paired else "registered_sid" if expected else None}


@app.delete("/api/local-settings/api-tokens/{account_id}")
def remove_local_api_token(account_id: str, request: Request, db: DbSession):
    _require_local_settings_request(request)
    _require_manager_after_setup(request, db)
    reserve_registry_write(db)
    _token_settings_account(db, account_id, request)
    if environment_token(settings, account_id):
        raise HTTPException(409, "token_managed_by_environment")
    delete_token(account_id)
    account = db.get(Account, account_id)
    if account is not None and not settings.demo_mode and not account_token(settings, account_id):
        account.status = "not_configured"
        db.commit()
    return {"ok": True, "account_id": account_id, "configured": bool(account_token(settings, account_id))}


@app.get("/api/chats")
def list_chats(
    request: Request,
    db: DbSession,
    account_id: str = Query(default="all"),
    q: str = Query(default="", max_length=200),
    read_filter: Literal["all", "unread"] = Query(default="all"),
    report_filter: Literal["all", "missing", "draft", "complete"] = Query(default="all"),
    note_filter: Literal["all", "present", "absent"] = Query(default="all"),
    article: str = Query(default="", max_length=120),
    category: str = Query(default="", max_length=180),
    date_from: date | None = None,
    date_to: date | None = None,
    review_filter: Literal["all", "present", "absent"] = Query(default="all"),
    review_rating: int | None = Query(default=None, ge=1, le=5),
    review_status: str = Query(default="", max_length=40),
    return_filter: Literal["all", "present", "absent"] = Query(default="all"),
    return_status: str = Query(default="", max_length=80),
    limit: int = Query(default=300, ge=50, le=500),
    cursor: str | None = Query(default=None, max_length=500),
):
    if db.get_bind().dialect.name == "sqlite":
        connection = db.connection()
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN")
    # Ignore a stale filter after permission revocation. Filtering itself can
    # reveal report status even if the report detail is inaccessible.
    user = getattr(request.state, "auth_user", None)
    if user is not None and "reports" not in user.permissions:
        report_filter = "all"
    list_snapshot = chat_delta.snapshot(db)
    base_conditions = [] if settings.demo_mode else [Chat.is_demo.is_(False)]
    if account_id != "all":
        base_conditions.append(Chat.account_id == account_id)
    needle = q.strip()
    if needle:
        # SQLite LIKE lowercases ASCII only. REGEXP uses Unicode-aware Python
        # matching, and escaping keeps % and _ as literal search characters.
        pattern = "(?i)" + re.escape(needle)
        message_condition = exists(select(Message.id).where(
            Message.chat_id == Chat.id,
            Message.account_id == Chat.account_id,
            Message.text.regexp_match(pattern),
        ).correlate(Chat))
        if len(needle) >= 3 and db.execute(text("SELECT 1 FROM sqlite_master WHERE name='messages_fts'")).first():
            # Quote the trigram query so FTS treats search operators as literal text.
            phrase = '"' + needle.replace('"', '""') + '"'
            # A correlated EXISTS would repeat the FTS lookup for every chat.
            message_condition = tuple_(Chat.id, Chat.account_id).in_(select(Message.chat_id, Message.account_id).where(
                Message.id.in_(select(literal_column("rowid")).select_from(text("messages_fts")).where(
                    text("messages_fts MATCH :fts").bindparams(fts=phrase))),
                Message.text.regexp_match(pattern),
            ))
        base_conditions.append(
            or_(
                Chat.buyer_name.regexp_match(pattern),
                Chat.article.regexp_match(pattern),
                Chat.seller_article.regexp_match(pattern),
                Chat.product.regexp_match(pattern),
                Chat.preview.regexp_match(pattern),
                message_condition,
            )
        )
    clock = activity_column(db)
    base_conditions.extend(build_chat_filter_conditions(
        activity=clock,
        report_filter=report_filter, note_filter=note_filter, article=article,
        category=category, date_from=date_from, date_to=date_to,
        review_filter=review_filter, review_rating=review_rating,
        review_status=review_status, return_filter=return_filter,
        return_status=return_status,
    ))

    metrics = db.execute(
        select(
            func.count(Chat.id),
            func.coalesce(func.sum(case((personal_unread(db) > 0, 1), else_=0)), 0),
        ).where(*base_conditions)
    ).one()
    counts = {
        "all": int(metrics[0] or 0),
        "unread": int(metrics[1] or 0),
    }

    stamp = clock.label("message_clock")
    statement = select(Chat, stamp).options(selectinload(Chat.account)).where(*base_conditions)
    if read_filter == "unread":
        statement = statement.where(personal_unread(db) > 0)
    extra_filters = [report_filter, note_filter, article.strip(), category.strip(),
                     date_from.isoformat() if date_from else "", date_to.isoformat() if date_to else "",
                     review_filter, review_rating, review_status.strip(), return_filter, return_status.strip()]
    if extra_filters == ["all", "all", "", "", "", "", "all", None, "", "all", ""]:
        # Preserve cursors issued by the earlier list route when no new filter
        # is selected; all other changes get an isolated opaque cursor scope.
        scope = f"{read_filter}:{hashlib.sha256(needle.casefold().encode('utf-8')).hexdigest()[:20]}"
    else:
        canonical = json.dumps([needle.casefold(), *extra_filters], ensure_ascii=False,
                               separators=(",", ":"))
        scope = f"{read_filter}:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:20]}"
    if cursor:
        point, row_id = _read_page_cursor(cursor, "chats", account_id, scope)
        statement = statement.where(_older_than(Chat, clock, point, row_id))
    statement = statement.order_by(stamp.desc(), Chat.id.desc())
    rows = db.execute(statement.limit(limit + 1)).all()
    chats = [row[0] for row in rows[:limit]]
    activity = visible_activity(db, chats)
    has_more = len(rows) > limit
    shown_total = counts[read_filter]
    versions = dict(db.execute(select(Message.chat_id, func.max(Message.id)).join(
        Chat, (Chat.id == Message.chat_id) & (Chat.account_id == Message.account_id)
    ).where(
        Message.chat_id.in_([chat.id for chat in chats])
    ).group_by(Message.chat_id)).all()) if chats else {}
    unread_by_id = personal_counts(db, chats)
    photos = chat_product_photos(db, chats)
    eligible = (account_id != "all" and not cursor and read_filter == "all"
                and not needle and extra_filters == ["all", "all", "", "", "", "", "all", None, "", "all", ""])
    return {
        "chats": [dict(chat_payload(chat, activity=activity.get(chat.id)), unread=unread_by_id[chat.id], message_revision=versions.get(chat.id, 0),
                       product_photo_url=photos.get(chat.id)) for chat in chats],
        "counts": counts,
        "shown_total": shown_total,
        "limit": limit,
        "truncated": has_more,
        "has_more": has_more,
        "next_cursor": _page_cursor("chats", account_id, scope, rows[limit - 1][1], chats[-1].id) if has_more and chats else None,
        "list_revision": chat_delta.token(
            account_id, list_snapshot[0], eligible, settings.demo_mode, list_snapshot[2],
            limit if eligible else 0, [chat.id for chat in chats] if eligible else (),
        ) if list_snapshot else None,
        "list_snapshot": chat_delta.token(
            account_id, list_snapshot[0], False, settings.demo_mode, list_snapshot[2],
        ) if list_snapshot else None,
    }


@app.get("/api/chat-list-changes")
def chat_list_changes(db: DbSession, account_id: str = Query(max_length=100),
                      since: str = Query(max_length=10000)):
    if db.get_bind().dialect.name == "sqlite":
        connection = db.connection()
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN")
    current = chat_delta.snapshot(db)
    previous = chat_delta.read_token(since, account_id, settings.demo_mode)
    if (not current or not previous or previous[0] > current[0] or previous[0] < current[1]
            or previous[2] != current[2]):
        return {"kind": "reset"}
    sequence, eligible, _, limit, window = previous
    clause = "" if account_id == "all" else " AND account_id=:account"
    ids = list(db.execute(text(
        "SELECT chat_id FROM chat_list_changes WHERE seq>:seq" + clause + " LIMIT 501"
    ), {"seq": sequence, "account": account_id}).scalars())
    revision = chat_delta.token(account_id, current[0], eligible, settings.demo_mode, current[2], limit, window)
    snapshot = chat_delta.token(account_id, current[0], False, settings.demo_mode, current[2])
    if not ids:
        return {"kind": "unchanged", "list_revision": revision, "list_snapshot": snapshot}
    if not eligible or len(ids) > 500:
        return {"kind": "reset"}
    conditions = [Chat.account_id == account_id]
    if not settings.demo_mode:
        conditions.append(Chat.is_demo.is_(False))
    stamp = activity_column(db).label("message_clock")
    rows = db.execute(select(Chat.id, stamp).where(*conditions).order_by(
        stamp.desc(), Chat.id.desc()).limit(limit + 1)).all()
    selected, has_more = rows[:limit], len(rows) > limit
    ordered = [row[0] for row in selected]
    changed = set(ids)
    previous_ids = set(window)
    needed = [chat_id for chat_id in ordered if chat_id in changed or chat_id not in previous_ids]
    chats = db.scalars(select(Chat).options(selectinload(Chat.account)).where(
        *conditions, Chat.id.in_(needed))).all()
    versions = dict(db.execute(select(Message.chat_id, func.max(Message.id)).where(
        Message.account_id == account_id, Message.chat_id.in_(needed)).group_by(Message.chat_id)).all())
    unread_by_id = personal_counts(db, chats)
    photos = chat_product_photos(db, chats)
    count, unread = db.execute(select(
        func.count(Chat.id), func.coalesce(func.sum(case((personal_unread(db) > 0, 1), else_=0)), 0)
    ).where(*conditions)).one()
    revision = chat_delta.token(account_id, current[0], True, settings.demo_mode, current[2], limit, ordered)
    activity = visible_activity(db, chats)
    scope = "all:" + hashlib.sha256(b"").hexdigest()[:20]
    return {
        "kind": "delta", "list_revision": revision, "list_snapshot": snapshot,
        "upserts": [dict(chat_payload(chat, activity=activity.get(chat.id)), unread=unread_by_id[chat.id], message_revision=versions.get(chat.id, 0),
                         product_photo_url=photos.get(chat.id)) for chat in chats],
        "removed": [chat_id for chat_id in window if chat_id not in set(ordered)],
        "order": ordered, "counts": {"all": count, "unread": unread},
        "has_more": has_more, "next_cursor": _page_cursor(
            "chats", account_id, scope, selected[-1][1], selected[-1][0]
        ) if has_more and selected else None,
    }


@app.get("/api/chats/{chat_id}")
def get_chat(chat_id: int, db: DbSession, request: Request, account_id: str | None = None):
    chat = db.scalar(
        select(Chat)
        .options(selectinload(Chat.account))
        .where(Chat.id == chat_id)
    )
    if chat is None or (chat.is_demo and not settings.demo_mode) or (account_id is not None and chat.account_id != account_id):
        raise HTTPException(404, "Чат не найден")
    revision = chat_message_revision(db, chat)
    rows = db.scalars(
        select(Message)
        .where(Message.chat_id == chat_id, Message.account_id == chat.account_id)
        .order_by(Message.occurred_at.desc(), Message.id.desc())
        .limit(251)
    ).all()
    has_more = len(rows) > 250
    messages = list(reversed(rows[:250]))
    payload = chat_payload(chat, activity=visible_activity(db, [chat]).get(chat.id))
    payload["unread"] = personal_counts(db, [chat])[chat.id]
    payload["message_revision"] = revision
    payload["delivery_samples"] = chat_samples(db.get_bind(), chat.account_id, chat_id, messages)
    payload["messages"] = [message_payload(message) for message in messages]
    payload["messages_truncated"] = has_more
    payload["messages_has_more"] = has_more
    payload["messages_next_cursor"] = _page_cursor("messages", chat.account_id, str(chat.id), messages[0].occurred_at, messages[0].id) if has_more else None
    payload["case_card"] = case_card_payload(db, chat, demo=settings.demo_mode)
    payload["case_context"] = payload["case_card"]["case_context"]
    payload["report_summary"] = chat_report_summary(db, chat, getattr(request.state, "auth_user", None))
    return payload


@app.get("/api/chats/{chat_id}/messages")
def get_older_messages(chat_id: int, db: DbSession, account_id: str = Query(),
                       cursor: str = Query(max_length=500), limit: int = Query(default=250, ge=1, le=250)):
    """Read an older local message page for exactly one cabinet and chat."""
    chat = db.scalar(select(Chat).where(Chat.id == chat_id, Chat.account_id == account_id))
    if chat is None or (chat.is_demo and not settings.demo_mode):
        raise HTTPException(404, "Чат не найден в выбранном кабинете")
    point, row_id = _read_page_cursor(cursor, "messages", account_id, str(chat_id))
    rows = db.scalars(
        select(Message)
        .where(Message.chat_id == chat_id, Message.account_id == account_id,
               _older_than(Message, Message.occurred_at, point, row_id))
        .order_by(Message.occurred_at.desc(), Message.id.desc())
        .limit(limit + 1)
    ).all()
    has_more = len(rows) > limit
    messages = list(reversed(rows[:limit]))
    return {
        "chat_id": chat_id, "account_id": account_id,
        "messages": [message_payload(message) for message in messages],
        "has_more": has_more,
        "next_cursor": _page_cursor("messages", account_id, str(chat_id), messages[0].occurred_at, messages[0].id) if has_more else None,
    }


@app.get("/api/chats/{chat_id}/case-card")
def get_case_card(chat_id: int, db: DbSession, request: Request, return_number: str | None = None,
                  account_id: str | None = None):
    """Всегда читает локальный кеш: при открытии панели запросов к WB нет."""
    chat = db.scalar(select(Chat).options(selectinload(Chat.account)).where(Chat.id == chat_id))
    if chat is None or (chat.is_demo and not settings.demo_mode) or (account_id is not None and chat.account_id != account_id):
        raise HTTPException(404, "Чат не найден")
    payload = case_card_payload(db, chat, demo=settings.demo_mode, return_number=return_number)
    if return_number and return_number not in payload["return"].get("linked_numbers", []):
        raise HTTPException(404, "Заявка не найдена в этом чате")
    payload["report_summary"] = chat_report_summary(db, chat, getattr(request.state, "auth_user", None))
    return payload


@app.get("/api/chats/{chat_id}/note")
def get_chat_note(chat_id: int, account_id: str, db: DbSession):
    chat = db.get(Chat, chat_id)
    if chat is None or (chat.is_demo and not settings.demo_mode) or chat.account_id != account_id:
        raise HTTPException(404, "Чат не найден в выбранном кабинете")
    note = db.scalar(select(ChatNote).where(ChatNote.chat_id == chat_id, ChatNote.account_id == account_id))
    return {"account_id": account_id, "chat_id": chat_id, "text": note.text if note else "", "author": note.author if note else None, "updated_at": iso(note.updated_at) if note else None}


@app.get("/api/reply-templates/{account_id}")
def list_reply_templates(account_id: str, request: Request, db: DbSession, kind: TemplateKind = "chat"):
    return template_list(db, account_id, getattr(request.state, "auth_user", None), kind)


@app.post("/api/reply-templates/{account_id}")
def add_reply_template(account_id: str, body: NewReplyTemplate, request: Request, db: DbSession):
    _require_local_auth_request(request)
    return create_template(db, account_id, getattr(request.state, "auth_user", None), body)


@app.delete("/api/reply-templates/{account_id}/{template_id}")
def remove_reply_template(account_id: str, template_id: int, request: Request, db: DbSession, kind: TemplateKind = "chat"):
    _require_local_auth_request(request)
    return delete_template(db, account_id, getattr(request.state, "auth_user", None), template_id, kind)


@app.put("/api/chats/{chat_id}/note")
def put_chat_note(chat_id: int, body: ChatNoteBody, db: DbSession):
    chat = db.get(Chat, chat_id)
    if chat is None or (chat.is_demo and not settings.demo_mode) or chat.account_id != body.account_id:
        raise HTTPException(404, "Чат не найден в выбранном кабинете")
    note = db.scalar(select(ChatNote).where(ChatNote.chat_id == chat_id, ChatNote.account_id == body.account_id))
    if note is None:
        note = ChatNote(account_id=body.account_id, chat_id=chat_id)
        db.add(note)
    note.text = body.text
    note.author = body.author
    note.updated_at = utcnow()
    db.commit()
    return {"ok": True, "account_id": body.account_id, "chat_id": chat_id, "updated_at": iso(note.updated_at)}


@app.post("/api/internal-wb/pair")
def pair_internal_wb(body: InternalPairBody, request: Request, db: DbSession):
    require_internal_bridge(request)
    if not body.confirm:
        raise HTTPException(409, "Привязку SID необходимо подтвердить вручную")
    reserve_registry_write(db)
    if not is_enabled_account(db, body.account_id, settings.active_account_ids):
        raise HTTPException(404, "account_not_active")
    _check_sid_owner(db, body.account_id, body.supplier_id.strip().lower())
    reg = db.get(CabinetRegistration, body.account_id)
    if reg:
        if not reg.adspower_profile_id or reg.adspower_profile_version != body.profile_version:
            raise HTTPException(409, "profile_config_changed")
        reg.confirmed_profile_version = reg.adspower_profile_version
    try:
        binding = pair_internal(db, body.account_id, body.supplier_id)
    except BridgeError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "account_id": binding.account_id, "supplier_id": binding.supplier_id, "confirmed_at": iso(binding.confirmed_at)}


@app.post("/api/internal-wb/ingest")
def ingest_internal_wb(body: InternalIngestBody, request: Request, db: DbSession):
    require_internal_bridge(request)
    reserve_registry_write(db)
    if not is_enabled_account(db, body.account_id, settings.active_account_ids):
        raise HTTPException(404, "account_not_active")
    reg = db.get(CabinetRegistration, body.account_id)
    if reg and (not current_browser_profile(reg, body.supplier_id.strip().lower()) or body.profile_version != reg.adspower_profile_version):
        raise HTTPException(403, "profile_config_changed")
    if body.source_key == "discovery" and not settings.internal_wb_discovery:
        raise HTTPException(409, "Discovery выключен в настройках CRM")
    purge_observations(db, retention_days=settings.internal_wb_raw_retention_days, commit=False)
    allowed = {item.strip().lower() for item in settings.internal_wb_allowed_hosts.split(",") if item.strip()}
    try:
        created, observation_id = ingest_internal(db, body.model_dump(), allowed_hosts=allowed, max_bytes=settings.internal_wb_max_response_bytes)
    except BridgeError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"ok": True, "created": created, "observation_id": observation_id}


@app.post("/api/internal-wb/heartbeat")
def internal_wb_heartbeat(body: Heartbeat, request: Request, db: DbSession):
    require_internal_bridge(request)
    reserve_registry_write(db)
    try:
        registered = db.get(CabinetRegistration, body.account_id)
        if registered and (not current_browser_profile(registered, body.supplier_id.strip().lower())
                           or body.profile_version != registered.adspower_profile_version):
            raise UnconfirmedBinding()
        accepted = record_heartbeat(db, body, enabled_account_ids(db, settings.active_account_ids))
    except UnconfirmedBinding as exc:
        raise HTTPException(403, "Подключение не подтверждено для активного кабинета") from exc
    except ReconnectRequired as exc:
        raise HTTPException(409, "Необходимо заново подтвердить подключение моста") from exc
    return {"ok": True, "accepted": accepted, "heartbeat_interval_seconds": INTERVAL_SECONDS,
            "heartbeat_timeout_seconds": TIMEOUT_SECONDS}


@app.get("/api/internal-wb/status")
def internal_wb_status(request: Request, db: DbSession):
    require_internal_bridge(request)
    purged = purge_observations(db, retention_days=settings.internal_wb_raw_retention_days)
    rows = db.scalars(select(InternalWbAccountBinding).order_by(InternalWbAccountBinding.account_id)).all()
    registrations = {r.account_id: r for r in db.scalars(select(CabinetRegistration))}
    return {"enabled": True, "discovery": settings.internal_wb_discovery, "retention_days": settings.internal_wb_raw_retention_days, "purged": purged,
            "accounts": [{"account_id": row.account_id, "supplier_id": row.supplier_id, "confirmed_at": iso(row.confirmed_at),
                          "last_seen_at": iso(row.last_seen_at),
                          "needs_profile_confirmation": row.account_id in registrations and not current_browser_profile(registrations[row.account_id], row.supplier_id)}
                         for row in rows]}


@app.get("/api/internal-wb/registered-profiles")
def registered_bridge_profiles(request: Request, db: DbSession):
    require_internal_bridge(request)
    rows = db.execute(select(CabinetRegistration, Account.name, InternalWbAccountBinding.supplier_id)
                      .join(Account, Account.id == CabinetRegistration.account_id)
                      .outerjoin(InternalWbAccountBinding, InternalWbAccountBinding.account_id == Account.id)
                      .where(Account.enabled.is_(True), CabinetRegistration.adspower_profile_id.is_not(None)))
    return {"profiles": [{"account_id": reg.account_id, "profile_id": reg.adspower_profile_id,
                          "entity_name": reg.adspower_entity_name or name, "supplier_id": reg.supplier_id,
                          "profile_version": reg.adspower_profile_version, "paired": current_browser_profile(reg, paired_sid)}
                         for reg, name, paired_sid in rows]}


@app.get("/api/internal-wb/discovery")
def internal_wb_discovery(request: Request, db: DbSession):
    require_internal_bridge(request)
    rows = db.scalars(select(InternalWbEndpointSchema).order_by(InternalWbEndpointSchema.last_seen_at.desc())).all()
    return {"enabled": settings.internal_wb_discovery, "schemas": [{"host": row.host, "path": row.path, "method": row.method, "keys": json.loads(row.observed_keys_json or "[]"), "sample_count": row.sample_count, "last_seen_at": iso(row.last_seen_at)} for row in rows]}


@app.delete("/api/internal-wb/observations")
def delete_internal_wb_observations(request: Request, db: DbSession, account_id: str | None = None):
    require_internal_bridge(request)
    if account_id is not None and db.get(Account, account_id) is None:
        raise HTTPException(404, "Кабинет не найден")
    deleted = clear_observations(db, account_id=account_id)
    return {"ok": True, "deleted": deleted, "account_id": account_id, "business_data_untouched": True}


@app.post("/api/chats/{chat_id}/return-decision")
async def send_return_decision(chat_id: int, body: ReturnDecisionBody, request: Request, db: DbSession):
    _require_local_auth_request(request)
    chat = db.get(Chat, chat_id)
    if chat is None or (chat.is_demo and not settings.demo_mode):
        raise HTTPException(404, "Чат не найден")
    if chat.is_demo:
        raise HTTPException(403, "В демонстрационном чате решения по возвратам выключены")
    card = case_card_payload(db, chat, demo=False, return_number=body.confirmation)
    numbers = card["return"]["linked_numbers"]
    if body.confirmation not in numbers:
        raise HTTPException(409, "Выбранная заявка не связана с этим чатом")
    snapshot = find_snapshot(db, settings, chat.account_id, body.confirmation)
    return await apply_decision(db, snapshot, settings, getattr(request.state, "auth_user", None), body, WBCaseClient)


@app.get("/api/workspace/returns/{account_id}/{request_number}/decision")
def get_workspace_return_decision(account_id: str, request_number: str, request: Request, db: DbSession):
    _require_local_auth_request(request)
    snapshot = find_snapshot(db, settings, account_id, request_number)
    return decision_view(db, snapshot, settings, getattr(request.state, "auth_user", None))


@app.post("/api/workspace/returns/{account_id}/{request_number}/decision")
async def send_workspace_return_decision(account_id: str, request_number: str, body: ReturnDecisionBody,
                                         request: Request, db: DbSession):
    _require_local_auth_request(request)
    snapshot = find_snapshot(db, settings, account_id, request_number)
    return await apply_decision(db, snapshot, settings, getattr(request.state, "auth_user", None), body, WBCaseClient)


@app.get("/api/chats/{chat_id}/product")
def get_product(chat_id: int, db: DbSession):
    """Совместимый адрес старого интерфейса; теперь это только быстрый локальный кеш."""
    chat = db.scalar(select(Chat).options(selectinload(Chat.account)).where(Chat.id == chat_id))
    if chat is None or (chat.is_demo and not settings.demo_mode):
        raise HTTPException(404, "Чат не найден")
    payload = case_card_payload(db, chat, demo=settings.demo_mode)
    payload["diagnostics"].update({
        "app_version": APP_VERSION,
        "account_id": chat.account_id,
        "nm_id": payload.get("card", {}).get("nm_id"),
        "token_configured": bool(account_token(settings, chat.account_id)),
    })
    return payload


@app.post("/api/chats/read-all")
def mark_all_read(request: Request, db: DbSession):
    actor = getattr(request.state, "auth_user", None)
    if not actor or not actor.can("chats") or READ_ONLY in actor.permissions:
        raise HTTPException(403, "Нет доступа")
    # INSERT ... SELECT takes a single SQLite write snapshot across all enabled cabinets.
    result = db.execute(text("""
        INSERT INTO personal_chat_reads(user_id,chat_id,offset_count)
        SELECT :uid,c.id,c.unread FROM chats c JOIN accounts a ON a.id=c.account_id
        LEFT JOIN personal_chat_reads r ON r.chat_id=c.id AND r.user_id=:uid
        WHERE a.enabled=1 AND (:demo OR c.is_demo=0) AND c.unread>coalesce(r.offset_count,0)
        ON CONFLICT(user_id,chat_id) DO UPDATE SET offset_count=excluded.offset_count
    """), {"uid":actor.id, "demo":settings.demo_mode})
    changed = result.rowcount
    if changed and chat_delta.snapshot(db):
        db.execute(text("UPDATE chat_list_clock SET seq=seq+1, invalidated=seq+1 WHERE id=1"))
    db.commit()
    response_cache.clear_ttl()
    return {"ok": True, "chats": changed}


@app.post("/api/chats/{chat_id}/read")
def mark_read(chat_id: int, request: Request, db: DbSession,
              message_revision: Annotated[int, Body(embed=True, ge=0, strict=True)] = 0):
    if db.get_bind().dialect.name == "sqlite" and not db.connection().connection.driver_connection.in_transaction:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
    chat = db.get(Chat, chat_id, populate_existing=True)
    if chat is None or (chat.is_demo and not settings.demo_mode):
        raise HTTPException(404, "Чат не найден")
    principal = getattr(request.state, "auth_user", None)
    if not mark_read_at_revision(db, chat, message_revision, principal.id if principal else None, demo=settings.demo_mode):
        db.rollback()
        raise HTTPException(409, "В чате появились новые сообщения. Откройте его ещё раз, чтобы отметить их прочитанными.")
    db.commit()
    response_cache.clear_ttl()
    _, remaining = saved_chat_counts(db, [chat.account_id], include_demo=settings.demo_mode)[chat.account_id]
    return {"ok": True, "account_id": chat.account_id, "unread_count": remaining}


@app.get("/api/media/{account_id}/{source}/{row_id}/{key}")
async def customer_media(account_id: str, source: Literal["chat", "review", "question", "return"], row_id: int, key: str,
                         request: Request, db: DbSession):
    if request.headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
        raise HTTPException(403, "Открывайте вложения из CRM.")
    if not re.fullmatch("[0-9a-f]{64}", key) or not 0 < row_id < 2 ** 63:
        raise HTTPException(404, "Вложение не найдено.")
    delivery = request.app.state.media_delivery
    try:
        principal = getattr(request.state, "auth_user", None)
        if principal and READ_ONLY in principal.permissions:
            return await delivery.serve(db, settings, account_id, source, row_id, key, request.headers.get("range"),
                                        cache_only=True)
        return await delivery.serve(db, settings, account_id, source, row_id, key, request.headers.get("range"))
    except HTTPException as exc:
        if "text/html" not in request.headers.get("accept", ""):
            raise
        return PlainTextResponse(str(exc.detail), status_code=exc.status_code, headers=exc.headers)


@app.get("/api/chats/{chat_id}/send-intent")
def chat_send_intent(chat_id: int, db: DbSession, account_id: str, wb_chat_id: str, request_id: UUID | None = None):
    chat = db.get(Chat, chat_id)
    if chat is None or (chat.is_demo and not settings.demo_mode) or chat.account_id != account_id or chat.wb_chat_id != wb_chat_id:
        raise HTTPException(409, "Выбранный чат изменился. Откройте его заново")
    epoch = None if settings.demo_mode or chat.is_demo else check_external_send(
        db, chat.account_id, "chat", chat.wb_chat_id, preparing=True)
    old = db.get(ChatSendReceipt, (account_id, wb_chat_id, str(request_id))) if request_id else None
    status = old.status if old else None
    if not old and epoch and request_id:
        try:
            check_external_send(db, account_id, "chat", wb_chat_id, str(request_id), preparing=True)
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            status = "protected_before_restore"
    return {"restore_epoch": epoch, "status": status, "account_id": account_id, "wb_chat_id": wb_chat_id}


@app.post("/api/chats/{chat_id}/messages")
async def send_message(
    chat_id: int, body: Annotated[SendMessageBody, Depends(read_chat_message)], request: Request, db: DbSession,
):
    chat = db.scalar(select(Chat).options(selectinload(Chat.account)).where(Chat.id == chat_id))
    if chat is None or (chat.is_demo and not settings.demo_mode):
        raise HTTPException(404, "Чат не найден")
    text = body.text.strip()
    if not text and not body.files:
        raise HTTPException(422, "Введите сообщение или прикрепите файл")

    token = account_token(settings, chat.account_id)
    simulated = settings.demo_mode or chat.is_demo
    enforce_message_send_policy(simulated=simulated, allow_real_sends=settings.allow_send_messages)
    receipt = None
    principal = getattr(request.state, "auth_user", None)
    if (not simulated or body.account_id is not None or body.wb_chat_id is not None) and (
        body.account_id != chat.account_id or body.wb_chat_id != chat.wb_chat_id
    ):
        raise HTTPException(409, "Кабинет или чат WB изменился. Заново откройте нужную переписку")
    if not simulated:
        require_allowed(db, settings, chat.account_id, "chat")
        if body.request_id is None:
            raise HTTPException(422, "Для отправки нужен номер попытки. Обновите страницу")
        intent = str(body.request_id)
        check_external_send(db, chat.account_id, "chat", chat.wb_chat_id, intent,
                            str(body.restore_epoch) if body.restore_epoch else None)
        digest = body.digest()
        key = (chat.account_id, chat.wb_chat_id, intent)
        existing = db.get(ChatSendReceipt, key)
        if existing:
            if existing.text_sha256 != digest:
                raise HTTPException(409, "Этот номер попытки использован для другого сообщения")
            sent = db.get(Message, existing.message_id) if existing.status == "sent" and existing.message_id else None
            if sent:
                return {"message": message_payload(sent), "simulated": False}
            raise HTTPException(409, "Попытка уже зарегистрирована. Проверьте переписку WB перед новой отправкой")
        if not token:
            raise HTTPException(409, f"Для {chat.account.name} не настроен токен")
        if not chat.account.enabled:
            raise HTTPException(403, "Кабинет отключён")
        if chat.account_id.startswith("wb_"):
            try:
                if declared_seller_id(token) != paired_supplier_id(db, chat.account_id):
                    raise TokenIdentityError("wb_token_cabinet_binding_missing")
            except TokenIdentityError as exc:
                raise HTTPException(403, "Подтвердите профиль кабинета в AdsPower") from exc
        try:
            async with WBChatClient(token, settings.wb_chat_api_base_url) as client:
                if key[0].startswith("wb_"):
                    await client.verify_chat_send(key[0], settings)
                reply_sign = await client.refresh_reply_sign(chat.wb_chat_id)
                db.rollback()
                if db.get_bind().dialect.name == "sqlite":
                    db.connection().exec_driver_sql("BEGIN IMMEDIATE")
                require_allowed(db, settings, key[0], "chat")
                chat = db.get(Chat, chat_id)
                if (chat is None or chat.account_id != key[0] or chat.wb_chat_id != key[1]
                        or not chat.account.enabled or account_token(settings, key[0]) != token):
                    raise HTTPException(409, "Чат или настройки кабинета изменились. Сообщение не отправлено")
                chat.reply_sign = reply_sign
                receipt = ChatSendReceipt(account_id=key[0], wb_chat_id=key[1], request_id=intent, text_sha256=digest,
                                          actor_user_id=principal.id if principal else None)
                db.add(receipt)
                try:
                    db.commit()
                except IntegrityError as exc:
                    db.rollback()
                    raise HTTPException(409, "Попытка уже зарегистрирована") from exc
                try:
                    if body.files:
                        response = await client.send_message(reply_sign, text, body.files)
                    else:
                        response = await client.send_message(reply_sign, text)
                    result = response.get("result") if isinstance(response, dict) else None
                    if isinstance(result, dict) and result.get("chatID") not in (None, "", key[1]):
                        raise WBAPIError("WB вернул другой идентификатор чата")
                    if isinstance(response, dict) and (response.get("error") or response.get("success") is False):
                        raise WBAPIError("WB не подтвердил отправку сообщения")
                except WBQuotaWait:
                    db.delete(receipt)
                    db.commit()
                    raise
                except Exception as exc:
                    receipt.status = "indeterminate"
                    db.commit()
                    raise HTTPException(502, "Исход отправки не подтверждён. Проверьте переписку WB") from exc
        except WBQuotaWait as exc:
            minutes, seconds = divmod(exc.seconds, 60)
            wait = f"{minutes} мин {seconds} с" if minutes else f"{seconds} с"
            raise HTTPException(429, f"Сообщение не отправлено. Лимит запросов чата. Повторите через {wait}.",
                                headers={"Retry-After": str(exc.seconds)}) from exc
        except WBAPIError as exc:
            raise HTTPException(502, str(exc)) from exc

    sent_at = utcnow()
    if not simulated and isinstance(result, dict):
        stamp = _known_datetime(result.get("addTime"))
        if stamp and abs((stamp - sent_at).total_seconds()) < 60:
            sent_at = stamp
    message = Message(
        account_id=chat.account_id,
        chat_id=chat.id,
        wb_event_id=f"local-{chat.account_id}-{chat.id}-{utcnow().timestamp()}",
        sender="seller",
        text=text,
        occurred_at=sent_at,
        delivery_status="simulated" if simulated else "sent",
        actor_user_id=principal.id if principal and not simulated else None,
        raw_json=json.dumps({"sent_files": [f.metadata() for f in body.files]}, ensure_ascii=False)
        if body.files else "{}",
    )
    db.add(message)
    if receipt is not None:
        db.flush()
        receipt.message_id = message.id
        receipt.status = "sent"
        db.refresh(chat)
        reconcile_unread(db, chat.account_id, [chat])
    if not chat.updated_at or chat.updated_at.replace(tzinfo=None) <= sent_at.replace(tzinfo=None):
        chat.preview = text or body.files[0].name
        chat.updated_at = sent_at
    db.commit()
    db.refresh(message)
    return {"message": message_payload(message), "simulated": simulated}


@app.post("/api/accounts/{account_id}/sync")
async def sync_selected_account(account_id: str, db: DbSession):
    account = db.get(Account, account_id)
    if account is None or not is_enabled_account(db, account_id, settings.active_account_ids):
        raise HTTPException(404, "Кабинет не найден")
    try:
        chat_result = await run_sync(account_id)
        if chat_result.get("status") in {"not_configured", "demo", "syncing", "unavailable", "disabled", "interrupted", "backoff", "waiting"}:
            return {**chat_result, "case": {"status": "skipped"}}
        case_result = await run_case_sync(account_id)
        return {
            **chat_result,
            "status": "partial" if case_result.get("status") == "partial" else chat_result.get("status"),
            "case": case_result,
        }
    except WBQuotaWait:
        raise
    except Exception as exc:
        logger.exception("Ошибка ручной синхронизации %s", account_id)
        raise HTTPException(502, str(exc)) from exc


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host=settings.host, port=settings.port, reload=False)
