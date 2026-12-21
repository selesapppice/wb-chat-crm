"""Local, account-scoped source health and guarded official read-only retries."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from .wb_rate_limits import wb_http_status
from .account_registry import (
    current_browser_profile, enabled_account_filter, official_supplier_id, is_enabled_account, pilot_reader_scope,
)
from .config import Settings
from .analytics_calendar import MOSCOW
from .official_analytics import RATING_SOURCE, FEED_SOURCE, analytics_interval
from .communication_quota import LIST_SOURCES, COMMUNICATION_SOURCES, list_refresh_minutes, list_wait
from .feedback_paging import paging_progress
from .bridge_heartbeat import heartbeat_view
from .chat_sync_metrics import chat_gap_threshold_seconds, chat_sync_metrics
from .chat_delivery import delivery_stats
from .models import (
    Account, CabinetRegistration, Chat, InternalWbAccountBinding, InternalWbObservation, OrderSnapshot,
    SyncLog, SyncState,
)
from .services import AccountCredential, official_credential
from .wb_case_client import basic_wb_token
from .wb_token_identity import TokenIdentityError, check_account_binding


SOURCE_LABELS = {
    "chat_snapshot": "Чаты и сообщения",
    "feedbacks": "Отзывы",
    "feedback_links": "Связанные отзывы и дополнения",
    "questions": "Вопросы",
    "feedback_archive": "Архив отзывов",
    "returns": "Возвраты WB",
    "return_history": "История возвратов",
    "orders": "Статусы связанных заказов",
    "products": "Товары и цены",
    "catalog": "Каталог товаров",
    "item_rating_api": "Рейтинг товаров",
    "order_feed_api": "Лента заказов Analytics API",
    "adspower_f12": "AdsPower / F12",
}
OFFICIAL_READ_SOURCES = frozenset(SOURCE_LABELS) - {"adspower_f12"}
CAPTURE_KINDS = {
    "feedback_internal": "reviews", "questions_internal": "questions",
    "return_index": "returns", "return_internal": "returns",
    "return_archive_index": "return_archive", "return_archive_internal": "return_archive",
    "order_internal": "orders", "order_feed_internal": "orders", "discovery": "discovery",
}
STATUS_LABELS = {
    "success": "Получено", "partial": "Частично", "running": "Продолжается",
    "error": "Ошибка", "unavailable": "Недоступен", "pending": "Ещё не получено",
    "idle": "Ожидает", "syncing": "Обновляется", "connected": "Получено",
    "not_configured": "Нет токена", "passive": "Пассивное наблюдение",
    "ready": "Ожидает", "demo": "Демо", "backoff": "Пауза", "waiting": "Пауза",
}
TOKEN_ISSUES = {
    "test_token": "Для рабочего кабинета нужен рабочий токен WB.",
    "unbound": "Подтвердите SID этого кабинета в настройках интеграции.",
    "expired": "Срок сохранённого API-токена истёк. Замените токен в настройках кабинета.",
    "mismatch": "Сохранённый API-токен выдан другому кабинету. Замените его в настройках.",
    "invalid": "Не удалось проверить сохранённый API-токен. Замените его в настройках.",
    "unreadable": "Локальное хранилище токена недоступно.",
}


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    value = _utc(value)
    return value.isoformat() if value else None


def _safe_error(value: str | None, token: str) -> str | None:
    if not value:
        return None
    return value.replace(token, "[токен скрыт]")[:300] if token else value[:300]


def _interval_minutes(source: str, settings: Settings, state: SyncState | None, token: str = '', *, verified=False) -> int:
    if source == "feedback_archive":
        if verified and state and state.status == "partial":
            return 1
        if verified and state and state.status == "error" and wb_http_status(state.last_error) not in (401, 403, 429):
            return 5
        return 1440 if state and state.status == "success" else 180 if state and state.status == "error" else 5
    if source == "feedback_links":
        from .review_link_sync import interval_minutes
        return interval_minutes(state, not verified and basic_wb_token(token))
    if source in (RATING_SOURCE, FEED_SOURCE):
        return analytics_interval(source, state, token)
    intervals = {
        "chat_snapshot": 1,
        "feedbacks": settings.feedback_cache_minutes,
        "feedback_links": 180,
        "questions": settings.feedback_cache_minutes,
        "returns": settings.return_cache_minutes,
        "return_history": settings.return_history_cache_minutes,
        "orders": settings.order_cache_minutes,
        "products": 1,
        "catalog": 0 if state and state.status == "running" else 24 * 60,
    }
    return max(0, int(intervals[source]))


def retry_gate(
    db: Session, settings: Settings, account: Account, source: str, *,
    manager: bool, busy: bool = False, state: SyncState | None = None,
    attempt_at: datetime | None = None, error: str | None = None,
    enabled_ids: set[str] | None = None, credential: AccountCredential | None = None,
) -> tuple[bool, str | None, datetime | None]:
    """Never bypass per-source freshness, WB rate limits or cabinet locks."""
    if source not in OFFICIAL_READ_SOURCES:
        return False, "Источник работает только при открытом кабинете AdsPower; CRM не запускает приватные запросы.", None
    if not manager:
        return False, "Повтор доступен руководителю после входа в CRM.", None
    enabled = account.id in enabled_ids if enabled_ids is not None else is_enabled_account(db, account.id, settings.active_account_ids)
    if not enabled:
        return False, "Кабинет выключен в настройках CRM.", None
    if settings.demo_mode:
        return False, "В демонстрационном режиме запросы к WB отключены.", None
    if credential is None:
        credential = official_credential(db, settings, account.id)
    token = credential.token
    if not token:
        return False, TOKEN_ISSUES.get(credential.state, "Добавьте API-токен этого кабинета."), None
    if busy:
        return False, "Источник уже обновляется; дождитесь завершения цикла.", None
    if source == "catalog":
        try:
            supplier_id = official_supplier_id(db, account.id)
            if not supplier_id:
                return False, "Для каталога нужен SID при регистрации кабинета или подтверждённая привязка AdsPower.", None
            check_account_binding(token, supplier_id)
        except TokenIdentityError:
            return False, "Не удалось подтвердить принадлежность токена этому кабинету.", None
    if source == "orders" and not db.scalar(select(OrderSnapshot.id).where(
        OrderSnapshot.account_id == account.id).limit(1)):
        return False, "Нет связанных заказов с RID для официальной проверки статусов.", None
    if source == "products" and not db.scalar(select(Chat.id).where(
        Chat.account_id == account.id, Chat.article.is_not(None), Chat.is_demo.is_(False)).limit(1)):
        return False, "В сохранённых чатах пока нет артикулов для обновления товаров.", None

    last_error = error if error is not None else (state.last_error if state else None)
    last_attempt = _utc(attempt_at if attempt_at is not None else (state.last_sync_at if state else None))
    now = datetime.now(timezone.utc)
    if wb_http_status(last_error) in (401, 403):
        return False, "WB отклонил права токена; сохраните токен с нужной категорией доступа.", None
    if source not in LIST_SOURCES and wb_http_status(last_error) == 429 and last_attempt:
        retry_at = last_attempt + timedelta(hours=3)
        if retry_at > now:
            return False, "WB ограничил частоту запросов; повтор откроется после паузы.", retry_at
    verified = False
    if source in COMMUNICATION_SOURCES:
        from .communication_quota import verified_communication_reads
        verified = verified_communication_reads(account.id, token, settings)
        waiting = list_wait(db, account.id, source, token, now=now, verified=verified,
                            freshness_minutes=settings.feedback_cache_minutes)
        if waiting:
            return False, *waiting
    if last_attempt:
        interval = _interval_minutes(source, settings, state, token, verified=verified)
        if source in LIST_SOURCES:
            interval = list_refresh_minutes(state, token, interval, verified=verified)
        if source == "returns" and basic_wb_token(token):
            interval = max(60, interval)
        retry_at = last_attempt + timedelta(minutes=interval)
        if retry_at > now:
            return False, "Этот источник уже недавно проверялся; дождитесь разрешённого интервала.", retry_at
    return True, None, None


def source_panel(db: Session, settings: Settings, *, manager: bool,
                 busy_chats: set[str] | None = None, busy_cases: set[str] | None = None,
                 now: datetime | None = None) -> dict[str, Any]:
    busy_chats, busy_cases = busy_chats or set(), busy_cases or set()
    now = now or datetime.now(timezone.utc)
    accounts = db.scalars(select(Account).where(enabled_account_filter(settings.active_account_ids)).order_by(Account.name)).all()
    enabled_ids = {row.id for row in accounts}
    registrations = {r.account_id: r for r in db.scalars(select(CabinetRegistration)
                     .where(CabinetRegistration.account_id.in_(enabled_ids)))}
    observed = InternalWbObservation
    kind = case(CAPTURE_KINDS, value=observed.source_key, else_="other").label("capture_kind")
    capture = defaultdict(list)
    for cabinet, group, count, last in db.execute(select(
            observed.account_id, kind, func.count(), func.max(observed.observed_at),
    ).where(observed.account_id.in_(enabled_ids)).group_by(observed.account_id, kind)
            .order_by(observed.account_id, kind)):
        capture[cabinet].append({"kind": group, "count": count, "last_data_at": _iso(last)})
    from .seller_product_health import product_source_health
    from .seller_claim_archive import archive_source_health
    from .seller_product_schedule import permitted
    from .finance_sales_schedule import (
        ACCOUNT as pilot, SOURCE as FINANCE_SOURCE, permitted as finance_permitted, retry_time, history_coverage,
    )
    # Match the workers' scope once per panel. Additional read-only cabinets
    # do not disable the pilot, but a second Seller profile or write grant can.
    seller_enabled = pilot in enabled_ids and permitted(settings)
    finance_enabled = pilot in enabled_ids and finance_permitted(settings)
    pilot_allowed = (seller_enabled or finance_enabled) and pilot_reader_scope(db, settings.active_account_ids)
    result = []
    for account in accounts:
        credential = official_credential(db, settings, account.id)
        token = credential.token
        states = {row.source: row for row in db.scalars(select(SyncState).where(
            SyncState.account_id == account.id)).all()}
        latest_log = db.scalar(select(SyncLog).where(SyncLog.account_id == account.id)
                               .order_by(SyncLog.started_at.desc(), SyncLog.id.desc()).limit(1))
        checks = chat_sync_metrics(db, account.id, now)
        binding = db.scalar(select(InternalWbAccountBinding).where(
            InternalWbAccountBinding.account_id == account.id))
        registration = registrations.get(account.id)
        profile_missing = registration is not None and not registration.adspower_profile_id
        conflict = registration and binding and registration.supplier_id != binding.supplier_id
        sid_confirmed = binding is not None and (registration is None or current_browser_profile(registration, binding.supplier_id))
        capture_kinds = [] if conflict else capture[account.id]
        last_data_at = max((item["last_data_at"] for item in capture_kinds if item["last_data_at"]), default=None)
        observation_count = sum(item["count"] for item in capture_kinds)
        sources = []
        for source, label in SOURCE_LABELS.items():
            state = states.get(source)
            if source == "chat_snapshot":
                status = {"connected": "success", "syncing": "syncing"}.get(account.status, account.status)
                attempt_at = latest_log.finished_at or latest_log.started_at if latest_log else None
                success_at = datetime.fromisoformat(checks["last_success_at"]) if checks["last_success_at"] else None
                error = account.last_error or (latest_log.error if latest_log and latest_log.status == "error" else None)
                count = latest_log.chats_received if latest_log and latest_log.status in {"success", "partial"} else None
                result_label = (f"Последний цикл ({STATUS_LABELS.get(latest_log.status, latest_log.status)}): "
                                f"{latest_log.chats_received} чатов, {latest_log.events_received} событий"
                                if latest_log and latest_log.status in {"success", "partial"} else None)
                if (latest_log and latest_log.status == "success" and not latest_log.error
                        and latest_log.events_received == 0):
                    result_label += " — новых событий не сохранено"
                busy = account.id in busy_chats
            elif source == "adspower_f12":
                status = "passive" if settings.enable_internal_wb_capture and sid_confirmed else "unavailable"
                attempt_at = None
                success_at = None  # An observation is not a successful sync cycle.
                error = None
                count = observation_count
                result_label = f"Сохранено наблюдений: {observation_count}" if observation_count else None
                busy = False
            else:
                status = state.status if state else "pending"
                attempt_at = state.last_sync_at if state else None
                success_at = state.last_success_at if state else None
                error = state.last_error if state else None
                count = state.last_result_count if state else None
                result_label = (
                    f"Последний ответ: {count} записей" +
                    (f"; изменения: {'есть' if state.last_changed else 'нет'}"
                     if state.last_changed is not None else "")
                    if state and count is not None else None
                )
                if source in (RATING_SOURCE, FEED_SOURCE):
                    if status == "error" and not (error or "").strip():
                        error = "Причина предыдущего сбоя не записана. Следующая попытка пройдёт по расписанию."
                    if count is not None:
                        result_label = f"Последняя сохранённая страница · {count} позиций"
                        if state.cursor:
                            result_label += ". Загрузка не завершена"
                busy = account.id in busy_cases
            # Compute the official schedule even for a read-only viewer. Only the
            # actual retry route and an authenticated manager can start a request.
            eligible, reason, retry_at = retry_gate(
                db, settings, account, source, manager=True, busy=busy, state=state,
                attempt_at=attempt_at, error=error, enabled_ids=enabled_ids, credential=credential,
            )
            if eligible and not manager:
                reason = "Повтор доступен руководителю после входа в CRM."
            age = max(0, int((now - _utc(success_at)).total_seconds())) if success_at else None
            if source == "adspower_f12" and not settings.enable_internal_wb_capture:
                reason = "Пассивный сбор из AdsPower выключен в настройках запуска CRM."
            elif source == "adspower_f12" and profile_missing:
                reason = "Профиль AdsPower не указан в настройках кабинета."
            elif source == "adspower_f12" and conflict:
                reason = "SID привязки AdsPower расходится с зарегистрированным кабинетом."
            elif source == "adspower_f12" and not sid_confirmed:
                reason = "SID кабинета ещё не подтверждён; приватные запросы CRM не запускает."
            sources.append({
                "id": source, "label": label, "status": status,
                "status_label": STATUS_LABELS.get(status, status or "Ожидает"),
                "last_attempt_at": _iso(attempt_at), "last_success_at": _iso(success_at),
                "age_seconds": age, "last_data_at": last_data_at if source == "adspower_f12" else None,
                "last_result_count": count, "result_label": result_label,
                "last_error": _safe_error(error, token),
                "can_retry": eligible and manager, "retry_reason": reason, "retry_at": _iso(retry_at),
            })
            if source == "chat_snapshot":
                sources[-1]["checks"] = checks
                sources[-1]["delivery"] = delivery_stats(db.get_bind(), account.id)
                if not settings.demo_mode and token:
                    threshold = chat_gap_threshold_seconds(settings, account.id)
                    sources[-1]["freshness"] = (
                        "unconfirmed" if checks["age_seconds"] is None
                        else "stale" if checks["age_seconds"] > threshold else "fresh"
                    )
            elif source == "adspower_f12":
                sources[-1]["capture_kinds"] = capture_kinds
                sources[-1]["last_ingest_at"] = _iso(binding.last_seen_at) if binding and not conflict else None
                sources[-1].update(heartbeat_view(db, binding.id if sid_confirmed else None,
                                                  settings.enable_internal_wb_capture and not profile_missing, now))
                if profile_missing and settings.enable_internal_wb_capture:
                    sources[-1].update(heartbeat_status="profile_missing", heartbeat_label="Профиль AdsPower не указан")
            elif source in LIST_SOURCES and state:
                progress = paging_progress(state.cursor)
                sources[-1]["list_progress"] = progress
                if progress["mode"] or progress["history_pending"]:
                    sources[-1]["result_label"] = (f"За цикл получено уникальных записей: {count}"
                                                   if count is not None else None)
        seller_scheduled = account.id == pilot and seller_enabled and pilot_allowed
        sources.extend(product_source_health(
            db, account.id, now, scheduled=seller_scheduled and settings.seller_product_auto_refresh))
        if account.id == pilot:
            sources.append(archive_source_health(
                db, account.id, now, scheduled=seller_scheduled and settings.seller_return_archive_auto_refresh))
            finance = states.get(FINANCE_SOURCE)
            scheduled = finance_enabled and pilot_allowed
            progress = None
            if finance and finance.cursor:
                from .finance_sales_schedule import _checkpoint
                checkpoint = _checkpoint(finance.cursor, now.astimezone(MOSCOW).date())
                if checkpoint:
                    progress = f"Период {checkpoint[0].isoformat()} — {checkpoint[1].isoformat()}"
            finance_status = (finance.status if finance else "pending") if scheduled else "idle"
            sources.append({
                "id": FINANCE_SOURCE, "label": "Отчёт о реализации WB",
                "status": finance_status, "status_label": STATUS_LABELS.get(finance_status, finance_status),
                "last_attempt_at": _iso(finance.last_sync_at) if finance else None,
                "last_success_at": _iso(finance.last_success_at) if finance else None,
                "age_seconds": max(0, int((now - _utc(finance.last_success_at)).total_seconds()))
                               if finance and finance.last_success_at else None,
                "last_data_at": None, "last_result_count": finance.last_result_count if finance else None,
                "result_label": (progress or "Ежедневное обновление после 06:00 МСК")
                                if scheduled else "Обновление выключено",
                "last_error": ("WB ограничил частоту запросов. CRM ждёт разрешённого времени."
                               if finance and finance.last_error == "wb_rate_limited" else
                               "В отчёте WB обнаружены противоречия с сохранёнными операциями. Прежние данные сохранены."
                               if finance and (finance.last_error or "").startswith("sales_report_conflicts:") else
                               finance.last_error if finance else None),
                "can_retry": False, "retry_reason": "Ручной повтор в панели недоступен.",
                "retry_at": _iso(retry_time(finance.cursor)) if finance else None,
                "history_coverage": history_coverage(finance, now.astimezone(MOSCOW).date()),
            })
        result.append({
            "id": account.id, "name": account.name,
            "token_configured": bool(token), "token_stored": credential.stored, "token_state": credential.state,
            "sid_confirmed": sid_confirmed,
            "sources": sources,
        })
    return {"accounts": result}


async def sync_one_official_source(db: Session, settings: Settings, account_id: str,
                                   token: str, source: str) -> dict[str, Any]:
    """Run exactly one established official read-only loader."""
    from .case_services import (
        sync_catalog_cache, sync_feedback_cache, sync_order_cache,
        sync_product_cache, sync_return_cache, sync_return_history_cache,
    )
    from .official_analytics import sync_item_rating, sync_order_feed
    from .question_repository import sync_question_cache
    from .review_link_sync import sync_review_links
    from .feedback_archive import sync_feedback_archive

    workers = {
        "feedbacks": sync_feedback_cache,
        "feedback_links": sync_review_links,
        "feedback_archive": sync_feedback_archive,
        "questions": sync_question_cache,
        "returns": sync_return_cache,
        "return_history": sync_return_history_cache,
        "orders": sync_order_cache,
        "products": sync_product_cache,
        "catalog": sync_catalog_cache,
        "item_rating_api": sync_item_rating,
        "order_feed_api": sync_order_feed,
    }
    if source not in workers:
        raise ValueError("Этот источник нельзя повторять отдельно")
    return await workers[source](db, settings, account_id, token)
