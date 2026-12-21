"""Local operational evidence. Reading either endpoint never starts a job or sends to WB."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import os
import shutil

from fastapi import APIRouter, Depends, Response
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from .account_registry import LEGACY_DISPLAY_NAMES
from .wb_rate_limits import wb_http_status
from .config import get_settings
from .chat_sync_metrics import chat_gap_threshold_seconds
from .bridge_heartbeat import heartbeat_condition
from .ai_settings import local_ai_availability
from .local_backup import BackupError, sqlite_database_path
from .models import (
    ChatSendReceipt, InfrastructureIncident, ReplyActionLog, ReturnActionLog, ReturnScanProgress, SyncLog, SyncState,
)
from .reporting import DbSession
from .source_status import SOURCE_LABELS, STATUS_LABELS, source_panel
from .user_auth import require_operations_access


router = APIRouter(dependencies=[Depends(require_operations_access)])
logger = logging.getLogger(__name__)
PROCESS_STARTED = datetime.now(timezone.utc)
QUEUE_LABELS = {"review_reply": "Ответы на отзывы", "question_reply": "Ответы на вопросы",
                "return_decision": "Решения по возвратам", "return_scan": "Импорт заявок", "chat_message": "Сообщения в чатах"}
ISSUES = {
    "database_space": "Мало места на диске рабочей базы CRM",
    "chat_gap": "Давно не было успешной проверки сообщений WB",
    "source_error": "Ошибка обновления источника", "source_partial": "Источник получил данные с ошибкой",
    "source_access": "Источник отклонил доступ", "source_limit": "Источник ограничил частоту запросов",
    "capture_binding": "Для сбора Seller не подтверждён кабинет",
    "capture_heartbeat_stale": "От моста AdsPower перестали поступать сигналы связи",
    "capture_heartbeat_restore": "Сигнал связи отсутствовал до восстановления базы. Наблюдение начато заново",
    "pending": "Попытка отправки без результата", "indeterminate": "Результат отправки неопределён",
    "accepted_unverified": "Принятая отправка ожидает подтверждения", "backup_failed": "Ошибка резервного копирования",
    "backup_stale": "Резервная копия устарела",
    "backup_unconfirmed": "Нет подтверждённой резервной копии",
    "restore_held": "После восстановления действует защита отправок",
    "supervisor_restart": "CRM запущена после аварийного завершения", "sqlite_read": "Ошибка чтения SQLite",
    "ai_executor": "Включённый в настройках AI не может работать без подключённого исполнителя",
}
ERRORS = {"error", "unavailable", "backoff"}
UNCERTAIN = {"pending", "indeterminate", "accepted_unverified"}


def _utc(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _latest(*items):
    return max((parsed for v in items if (parsed := _utc(v)) is not None), default=None)


@dataclass(frozen=True)
class Signal:
    key: str
    state: str
    code: str
    component: str
    account: str | None
    at: datetime
    recovered: datetime | None = None


def supervisor_status():
    started = _utc(os.environ.get("WBCRM_SUPERVISOR_STARTED"))
    child = _utc(os.environ.get("WBCRM_SUPERVISOR_CHILD_STARTED"))
    failure = _utc(os.environ.get("WBCRM_SUPERVISOR_FAILURE"))
    count = os.environ.get("WBCRM_SUPERVISOR_RESTARTS", "")
    known = bool(started and child and started <= child and count.isascii() and count.isdecimal() and len(count) <= 9)
    return {"status": "managed_start" if known else "unknown", "started_at": started if known else None,
            "child_started_at": child if known else None, "restart_count": int(count) if known else None,
            "last_failure_at": failure if known and failure and started <= failure <= child else None}


def _sqlite(db, now):
    if db.get_bind().dialect.name != "sqlite":
        return {"status": "unknown", "journal_mode": None, "size_bytes": None, "checked_at": now}
    conn = db.connection()
    mode = conn.exec_driver_sql("PRAGMA journal_mode").scalar_one()
    pages = conn.exec_driver_sql("PRAGMA page_count").scalar_one()
    size = conn.exec_driver_sql("PRAGMA page_size").scalar_one()
    try:
        path = sqlite_database_path(str(db.get_bind().url))
        free = shutil.disk_usage(path.parent).free if path else None
    except (OSError, BackupError):
        free = None
    return {"status": "readable", "journal_mode": mode, "size_bytes": pages * size, "free_bytes": free, "checked_at": now}


def _backup(db, settings):
    try:
        path = sqlite_database_path(str(db.get_bind().url))
    except BackupError:
        path = None
    if path:
        from .local_backup import backup_status

        try:
            raw = backup_status(path, settings)
        except (OSError, ValueError):
            raw = {}
        # Never forward a path, exception, restore identifier, or an arbitrary extension field.
        labels = {"verified": "Проверена при создании", "recorded": "Найдена запись о создании проверенной копии",
                  "failed": "Последняя попытка копирования не удалась", "disabled": "Автоматическое копирование выключено",
                  "stale": "Резервная копия устарела",
                  "unknown": "Нет сведений о резервной копии"}
        state = raw.get("status") if raw.get("status") in labels else "unknown"
        reason = raw.get("reason")
        return {"status": state, "label": labels[state], "last_success_at": _utc(raw.get("last_success_at")),
                "last_failure_at": _utc(raw.get("last_failure_at")),
                "reason": reason if reason in ("Недостаточно места", "Ошибка создания или проверки") else None,
                "restore_held": raw.get("restore_held") if type(raw.get("restore_held")) is bool else None}
    return {"status": "unknown", "label": "Нет файловой SQLite для резервирования", "last_success_at": None,
            "last_failure_at": None, "reason": None, "restore_held": False}


def _issue(error, status, http_status):
    if status not in ERRORS and not (status == "partial" and error):
        return None
    if http_status in (401, 403):
        return "source_access"
    if http_status == 429:
        return "source_limit"
    return "source_partial" if status == "partial" else "source_error"


def _sources(db, settings, now, signals):
    known = {row["id"]: row for row in source_panel(db, settings, manager=False, now=now)["accounts"]}
    cabinets = tuple(dict.fromkeys([*(key for key in settings.active_account_ids if key in known), *known]))
    log_failure = dict(db.execute(select(SyncLog.account_id, func.max(func.coalesce(SyncLog.finished_at, SyncLog.started_at)))
                                  .where(SyncLog.status == "error", SyncLog.account_id.in_(cabinets))
                                  .group_by(SyncLog.account_id)).all())
    incident = InfrastructureIncident
    source_ids = {src["id"] for account in known.values() for src in account.get("sources", [])}
    last_seen = {(acc, src): stamp for acc, src, stamp in db.execute(select(
        incident.account_id, incident.component, func.max(incident.last_seen_at),
    ).where(incident.account_id.in_(cabinets), incident.component.in_(source_ids)).group_by(incident.account_id, incident.component))}
    result = []
    for cabinet in cabinets:
        account = known[cabinet]
        rows = []
        for src in account.get("sources", []):
            source = src["id"]
            status = src["status"] if src["status"] in STATUS_LABELS else "unknown"
            attempt, success = _utc(src["last_attempt_at"]), _utc(src["last_success_at"])
            if source not in ("chat_snapshot", "adspower_f12") and status == "success" and success is None:
                # Legacy rows stored a successful outcome and its time on the same SyncState.
                success = attempt
            error = src["last_error"] or ""
            status_code = wb_http_status(error)
            http_status = status_code if status_code in (401, 403, 429) else None
            code = _issue(error, status, http_status)
            failed_at = attempt
            if source == "chat_snapshot":
                last_good = _utc((src.get("checks") or {}).get("last_success_at"))
                threshold = chat_gap_threshold_seconds(settings, cabinet)
                gap_key = f"chat_gap:{cabinet}"
                if not account["token_configured"] or settings.demo_mode:
                    signals[gap_key] = Signal(gap_key, "healthy", "chat_gap", source, cabinet, now)
                elif last_good:
                    due = last_good + timedelta(seconds=threshold)
                    late = now > due
                    signals[gap_key] = Signal(gap_key, "problem" if late else "healthy", "chat_gap", source,
                                              cabinet, due if late else last_good)
            if source == "adspower_f12":
                code = {"stale": "capture_heartbeat_stale", "unbound": "capture_binding"}.get(src["heartbeat_status"])
                failed_at = _utc(src["heartbeat_stale_at"])
            failure = _latest(last_seen.get((cabinet, source)), log_failure.get(cabinet) if source == "chat_snapshot" else None,
                              failed_at if code else None)
            condition = f"source:{cabinet}:{source}"
            if source == "adspower_f12" and src["heartbeat_status"] == "profile_missing":
                # With no selected collector, these monitoring conditions no longer apply.
                for key in (condition, heartbeat_condition(cabinet)):
                    signals[key] = Signal(key, "healthy", "capture_binding", source, cabinet, now)
            elif source == "adspower_f12" and account.get("sid_confirmed") and settings.enable_internal_wb_capture:
                signals[condition] = Signal(condition, "healthy", "capture_binding", source, cabinet, now)
                condition = heartbeat_condition(cabinet)
            if code:
                signals[condition] = Signal(condition, "problem", code, source, cabinet, failed_at or now)
            elif source == "adspower_f12" and src["heartbeat_status"] in {"online", "detached"}:
                signals[condition] = Signal(condition, "healthy", "capture_heartbeat_stale", source, cabinet, _utc(src["last_heartbeat_at"]))
            elif status in {"success", "connected"} and success:
                signals[condition] = Signal(condition, "healthy", "source_error", source, cabinet, success)
            rows.append({"id": source, "label": src.get("label") or SOURCE_LABELS.get(source, "Источник данных"), "status": status, "status_label": STATUS_LABELS.get(status, "Неизвестно"),
                         "last_attempt_at": attempt, "last_success_at": success, "last_failure_at": failure,
                         "last_data_at": _utc(src["last_data_at"]), "last_result_count": src["last_result_count"],
                         "issue_code": code, "issue_label": ISSUES.get(code), "http_status": http_status if code else None,
                         "retry_at": _utc(src["retry_at"])})
            if source == "adspower_f12":
                rows[-1].update({k: src[k] for k in ("heartbeat_status", "heartbeat_label", "last_heartbeat_at",
                                                      "heartbeat_stale_at", "heartbeat_timeout_seconds", "capture_kinds", "last_ingest_at")})
        # Legacy account names can contain local login labels. Keep them out of diagnostics.
        label = LEGACY_DISPLAY_NAMES.get(cabinet, account["name"])
        result.append({"id": cabinet, "name": label, "enabled": True,
                       "token_configured": account["token_configured"], "token_stored": account["token_stored"],
                       "token_state": account["token_state"], "sid_confirmed": account["sid_confirmed"], "sources": rows})
    return result


def _queues(db, signals, open_items, cabinets):
    groups = defaultdict(list)
    open_keys = {item.open_key for item in open_items}
    def observe(key, account, queue, status, first, last):
        started = _utc(first)
        stamp = _latest(last, first)
        if status in UNCERTAIN:
            groups[account, queue, status].append((started, stamp))
            if status != "pending" or started < PROCESS_STARTED:
                signals[key] = Signal(key, "problem", status, queue, account, stamp)
        elif status in {"verified", "refused", "sent"}:
            signals[key] = Signal(key, "healthy", "indeterminate", queue, account, stamp)

    reply, decision = ReplyActionLog, ReturnActionLog
    # Read open attempts, plus old incident IDs to prove recovery against the same immutable log identity.
    # Text, hashes, source IDs, audit payloads and buyer information are deliberately never selected.
    for model, prefix, started, ended in (
        (reply, "reply", reply.created_at, reply.updated_at), (decision, "return", decision.requested_at, decision.completed_at),
    ):
        active_ids = [int(k.rsplit(":", 1)[1]) for k in open_keys if k.startswith(prefix + ":") and k.rsplit(":", 1)[1].isdecimal()]
        relevant = model.status.in_(UNCERTAIN | {"success", "error"})
        if active_ids:
            relevant = relevant | model.id.in_(active_ids)
        fields = [model.id, model.account_id, model.status, started, ended]
        if model is reply:
            fields.append(reply.kind)
        for key_id, acc, state, first, last, *kind in db.execute(select(*fields).where(model.account_id.in_(cabinets), relevant)):
            if kind and kind[0] not in {"review", "question"}:
                continue
            queue = kind[0] + "_reply" if kind else "return_decision"
            status = {"success": "accepted_unverified", "error": "indeterminate"}.get(state, state)
            key = f"{prefix}:{acc}:{key_id}"
            observe(key, acc, queue, status, first, last)
    receipt = ChatSendReceipt
    coverage = dict(db.execute(select(receipt.account_id, func.min(receipt.created_at)).where(
        receipt.account_id.in_(cabinets)).group_by(receipt.account_id)).all())
    old_chat = [item for item in open_items if item.open_key.startswith("chat:")]
    relevant = receipt.status.in_(("pending", "indeterminate"))
    if old_chat:
        relevant = relevant | ((receipt.status == "sent") & (
            receipt.updated_at >= min(item.first_seen_at for item in old_chat)))
    chat_receipts = select(receipt.account_id, receipt.wb_chat_id, receipt.request_id, receipt.status,
                           receipt.created_at, receipt.updated_at).where(receipt.account_id.in_(cabinets), relevant)
    for acc, chat, request_id, status, started, updated in db.execute(chat_receipts):
        # A stable digest of the composite key lets the UI refer to an episode without buyer chat identifiers.
        digest = hashlib.sha256(f"{len(chat)}:{chat}{request_id}".encode()).hexdigest()
        key = f"chat:{acc}:{digest}"
        if status != "sent" or key in open_keys:
            observe(key, acc, "chat_message", status, started, updated)
    progress = set(db.scalars(select(ReturnScanProgress.account_id).where(ReturnScanProgress.account_id.in_(cabinets))))
    cursors = db.execute(select(SyncState.account_id, SyncState.source, SyncState.last_sync_at).where(
        SyncState.account_id.in_(cabinets), SyncState.source.in_(("item_rating_api", "order_feed_api", "catalog")),
        SyncState.cursor.is_not(None), SyncState.cursor != "",
    ))
    result = []
    for (acc, kind, status), group in sorted(groups.items()):
        result.append({"account_id": acc, "kind": kind, "label": QUEUE_LABELS[kind], "status": status, "count": len(group),
                       "oldest_at": min(p[0] for p in group), "latest_at": max(p[1] for p in group)})
    for acc in cabinets:
        for kind in ("review_reply", "question_reply", "return_decision", "chat_message"):
            if not any((acc, kind, state) in groups for state in UNCERTAIN):
                unknown = kind == "chat_message" and acc not in coverage
                result.append({"account_id": acc, "kind": kind, "label": QUEUE_LABELS[kind], "status": "not_observed" if unknown else "clear",
                               "count": None if unknown else 0, "oldest_at": None, "latest_at": None})
        if acc in progress:
            result.append({"account_id": acc, "kind": "return_scan", "label": QUEUE_LABELS["return_scan"],
                           "status": "checkpoint", "count": 1, "oldest_at": None, "latest_at": None})
    for acc, src, stamp in cursors:
        result.append({"account_id": acc, "kind": src, "label": SOURCE_LABELS[src], "status": "checkpoint",
                       "count": 1, "oldest_at": None, "latest_at": _utc(stamp)})
    for item in result:
        if item["kind"] == "chat_message":
            item["coverage_start_at"] = _utc(coverage.get(item["account_id"]))
    return result


def _snapshot(db, settings, now):
    signals = {}
    sqlite = _sqlite(db, now)
    free = sqlite.get("free_bytes")
    warning = max(1, settings.database_warning_mib) * 1024 * 1024
    sqlite.update(warning_bytes=warning, low_space=None if free is None else free < warning)
    if free is not None:
        signals["database_space"] = Signal("database_space", "problem" if free < warning else "healthy",
                                           "database_space", "sqlite", None, now)
    backup = _backup(db, settings)
    supervisor = supervisor_status()
    status = backup["status"]
    if status == "failed":
        signals["backup"] = Signal("backup", "problem", "backup_failed", "backup", None, _utc(backup["last_failure_at"]) or now)
    elif status == "stale":
        signals["backup"] = Signal("backup", "problem", "backup_stale", "backup", None, now)
    elif status in {"verified", "recorded"} and _utc(backup["last_success_at"]):
        signals["backup"] = Signal("backup", "healthy", "backup_failed", "backup", None, now)
    elif status == "unknown" and settings.backup_enabled and not settings.demo_mode:
        signals["backup"] = Signal("backup", "problem", "backup_unconfirmed", "backup", None, now)
    if backup["restore_held"] is True:
        signals["restore"] = Signal("restore", "problem", "restore_held", "backup", None, now)
    elif backup["restore_held"] is False and status != "unknown":
        signals["restore"] = Signal("restore", "healthy", "restore_held", "backup", None, now)
    if supervisor["last_failure_at"]:
        signals["supervisor"] = Signal("supervisor", "recovered", "supervisor_restart", "supervisor", None,
                                       supervisor["last_failure_at"], supervisor["child_started_at"])
    open_items = db.scalars(select(InfrastructureIncident).where(InfrastructureIncident.open_key.is_not(None))).all()
    accounts = _sources(db, settings, now, signals)
    ai = local_ai_availability(db, {row["id"] for row in accounts if row["enabled"]})
    ai["requested_since"] = _utc(ai["requested_since"])
    signals["ai"] = Signal("ai", "problem" if ai["status"] == "unavailable" else "healthy", "ai_executor", "ai", None,
                           (ai["requested_since"] or now) if ai["status"] == "unavailable" else now)
    queues = _queues(db, signals, open_items, tuple(row["id"] for row in accounts))
    return {"checked_at": now, "sqlite": sqlite, "backup": backup, "supervisor": supervisor,
            "accounts": accounts, "queues": queues, "ai": ai}, signals, open_items


def _resolved(item, signal):
    return signal and signal.state == "healthy" and signal.at >= _utc(item.last_seen_at)


def _record(db, signals, open_items):
    active = {item.open_key: item for item in open_items}
    for key, signal in sorted(signals.items(), key=lambda item: (item[1].at, item[0])):
        old = active.get(key)
        if old is not None:
            if _resolved(old, signal):
                old.open_key, old.resolved_at = None, signal.at
            elif (signal.state == "problem" and signal.at >= _utc(old.last_seen_at)
                  and (signal.at > _utc(old.last_seen_at) or signal.code != old.issue_code)):
                old.last_seen_at, old.issue_code = signal.at, signal.code
        elif signal.state in {"problem", "recovered"}:
            existing = db.scalar(select(InfrastructureIncident.id).where(
                InfrastructureIncident.condition_key == key, InfrastructureIncident.first_seen_at == signal.at))
            if existing is None:
                db.add(InfrastructureIncident(condition_key=key, open_key=key if signal.state == "problem" else None,
                                              issue_code=signal.code, component=signal.component, account_id=signal.account,
                                              first_seen_at=signal.at, last_seen_at=signal.at, resolved_at=signal.recovered))


def _notification(condition, code, component, acc, first, last, resolved):
    label = SOURCE_LABELS.get(component) or QUEUE_LABELS.get(component)
    title = ISSUES.get(code, "Событие инфраструктуры")
    if label:
        title += " · " + label
    return {"key": f"{condition}@{_utc(first).isoformat()}", "status": "resolved" if resolved else "active",
            "severity": "warning" if code in UNCERTAIN | {"restore_held", "source_partial", "supervisor_restart"} else "error",
            "title": title, "account_id": acc, "component": component,
            "first_seen_at": _utc(first), "last_seen_at": _utc(last), "resolved_at": _utc(resolved)}


def _saved(item, signal=None):
    resolved = signal.at if _resolved(item, signal) else item.resolved_at
    return _notification(item.condition_key, item.issue_code, item.component, item.account_id,
                         item.first_seen_at, item.last_seen_at, resolved)


def infrastructure_status(db, settings):
    now = datetime.now(timezone.utc)
    try:
        data, signals, opened = _snapshot(db, settings, now)
        closed = db.scalars(select(InfrastructureIncident).where(InfrastructureIncident.resolved_at.is_not(None))
                            .order_by(InfrastructureIncident.resolved_at.desc(), InfrastructureIncident.id.desc()).limit(50)).all()
    except SQLAlchemyError:
        return {"checked_at": now, "status": "unavailable", "sqlite": {"status": "error", "checked_at": now},
                "backup": {"status": "unknown"}, "supervisor": supervisor_status(), "accounts": [], "queues": [],
                "ai": {"status": "unknown", "label": "Настройки AI прочитать не удалось"},
                "notifications": [_notification("sqlite", "sqlite_read", "sqlite", None, now, now, None)]}
    notices = [_saved(item, signals.get(item.open_key)) for item in opened]
    notices.extend(_saved(item) for item in closed)
    known = {item.open_key for item in opened}
    historic = {(item.condition_key, _utc(item.first_seen_at)) for item in closed}
    for s in signals.values():
        if s.state in {"problem", "recovered"} and s.key not in known and (s.key, s.at) not in historic:
            event = _notification(s.key, s.code, s.component, s.account, s.at, s.at, s.recovered)
            if s.at == now:
                event["key"] = f"current:{s.key}"
            notices.append(event)
    notices.sort(key=lambda n: (n["status"] == "active", n["resolved_at"] or n["first_seen_at"], n["key"]), reverse=True)
    data.update(status="attention" if any(n["status"] == "active" for n in notices) else "ok", notifications=notices)
    return data


def inspect_and_record(factory, settings):
    with factory() as db:
        _, signals, opened = _snapshot(db, settings, datetime.now(timezone.utc))
        _record(db, signals, opened)
        db.commit()


async def monitor_infrastructure(factory, settings, *, interval_seconds=60):
    while True:
        job = asyncio.create_task(asyncio.to_thread(inspect_and_record, factory, settings))
        try:
            await asyncio.shield(job)
        except asyncio.CancelledError:
            # Do not release the runtime's database lock while this thread is still committing.
            try:
                await job
            except Exception:
                logger.warning("Final infrastructure observation could not be recorded")
            raise
        except Exception:
            # Database errors can include SQL parameters. Keep this message constant.
            logger.warning("Local infrastructure observations could not be recorded")
        await asyncio.sleep(interval_seconds)


@router.get("/api/infrastructure/status")
def status_view(response: Response, db: DbSession):
    response.headers["Cache-Control"] = "no-store"
    return infrastructure_status(db, get_settings())


@router.get("/api/infrastructure/notice")
def notice_view(response: Response, db: DbSession):
    response.headers["Cache-Control"] = "no-store"
    row = InfrastructureIncident
    # A late-imported old failure is a new notification even when its source time precedes an older incident.
    result = db.execute(select(row, func.count().over()).where(row.open_key.is_not(None))
                        .order_by(row.id.desc()).limit(1)).first()
    latest, count = result if result else (None, 0)
    event = _saved(latest) if latest else {}
    return {"active_count": count, "latest_key": event.get("key"), "latest_at": event.get("first_seen_at"),
            "title": event.get("title")}
