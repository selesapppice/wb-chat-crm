"""Paginated metadata from local CRM evidence. Free-text fields never enter the response."""
from __future__ import annotations

import hashlib
import re
from datetime import timezone
from typing import Annotated
from urllib.parse import parse_qs, urlencode

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import String, and_, case, cast, func, literal, or_, select, tuple_, union_all
from sqlalchemy.orm import Session

from .config import get_settings
from .account_registry import enabled_account_filter
from .database import SessionLocal
from .models import (
    Account, AISettingChange, Chat, ChatNote, ChatSendReceipt, ChatUnreadInterval, InfrastructureIncident, InternalWbObservation, ManagerReport,
    ManagerReportOperation, ManagerReportRevision, Message, NegativeReason, NegativeReviewClassificationRevision, NegativeThresholdChange,
    ReplyActionLog, ReplyDraft, ReportPeriodNote, ReturnActionLog, ReturnSnapshot, ReviewSnapshot,
    ReviewVersion, SellerFeedbackHistory, SyncLog, User, UserAccessEvent,
)
from .question_repository import QuestionSnapshot
from .models import AIUnavailablePolicyChange, AIWorkItem
from .infrastructure import ISSUES, QUEUE_LABELS, SOURCE_LABELS
from .user_auth import Principal, require_operations_access

router = APIRouter()
MODULES = {"chats": "Чаты", "reviews": "Отзывы", "questions": "Вопросы", "returns": "Возвраты",
           "reports": "Отчёты", "negative": "Негатив", "ai_settings": "Настройки AI",
           "sync": "Синхронизация", "capture": "Наблюдения Seller", "fg": "Подсчёты F/G",
           "access": "Доступ в CRM", "infrastructure":"Инфраструктура"}
ACTORS = {"employee": "Сотрудник", "system": "Система", "unknown": "Автор не установлен"}
RESULTS = {"saved": "Сохранено", "sent": "Отправлено", "pending": "Ожидает подтверждения",
           "running": "Выполняется", "success": "Завершено", "partial": "Частично завершено", "error": "Ошибка",
           "verified": "Подтверждено WB", "accepted_unverified": "Принято без подтверждения результата",
           "refused": "Запрос отклонён", "indeterminate": "Результат не установлен",
           "enabled": "Включено", "disabled": "Выключено", "observed": "Зафиксировано",
           "opened": "Сбой зафиксирован", "resolved":"Сбой устранён",
           "pause": "Приостановить", "handoff": "Передать сотруднику",
           "unset": "Общее правило не задано", "inherit": "Наследовать общее правило",
           "paused_unavailable": "Генерация приостановлена", "needs_employee": "Передано сотруднику",
           "work_closed": "Локальная задача закрыта"}
ACTIONS = {"message": "Отправка сообщения из CRM", "read": "Чат отмечен прочитанным",
           "note": "Последнее сохранение заметки чата", "draft": "Последнее сохранение черновика ответа",
           "reply": "Отправка ответа в WB", "return": "Отправка решения по возврату", "report": "Изменение отчёта",
           "period_note": "Последнее сохранение примечания за период", "threshold": "Изменение порога негатива",
           "classification": "Изменение причин негатива", "ai": "Изменение настройки AI",
           "ai_policy": "Изменение правила при недоступности AI",
           "ai_work": "Запрошен черновик", "ai_work_close": "Задача обработана в CRM",
           "reason": "Добавлена причина в справочник негатива", "review_version": "Сохранена версия отзыва",
           "sync": "Синхронизация чатов WB", "capture": "Получено наблюдение кабинета", "fg": "Сохранён полный подсчёт F/G",
           "access": "Событие доступа в CRM", "chat_send":"Отправка сообщения из CRM",
           "incident_open":"Сбой инфраструктуры", "incident_close":"Восстановление инфраструктуры"}
REPORT_EVENTS = {"report_created": "Создан отчёт", "report_edited": "Изменён отчёт",
                 "report_follow_up_opened": "Начата повторная обработка обращения",
                 "report_follow_up_updated": "Поступило следующее сообщение покупателя",
                 "report_follow_up_completed": "Завершена повторная обработка обращения",
                 "operation_created": "Добавлена операция", "operation_edited": "Изменена операция",
                 "operation_voided": "Аннулирована операция", "legacy_baseline": "Сохранена исходная версия отчёта",
                 "legacy_import": "Перенесена прежняя операция", "legacy_operation_updated": "Обновлена операция отчёта"}
ACCESS_EVENTS = {"setup": "Первичная настройка учётной записи", "create": "Создана учётная запись",
                 "role_change": "Изменена роль учётной записи", "disable": "Отключена учётная запись",
                 "enable": "Включена учётная запись", "password_change": "Изменён пароль",
                 "two_factor_enabled": "Включён вход по коду", "two_factor_disabled": "Отключён вход по коду",
                 "recovery_code_used": "Использован резервный код",
                 "login": "Вход в CRM", "logout": "Выход из CRM", "rename":"Изменено имя учётной записи",
                 "access_change": "Изменены права доступа", "access_reset": "Права сброшены к набору роли",
                 "owner_claim": "Назначен владелец CRM", "owner_transfer_in": "Получены права владельца CRM",
                 "owner_transfer_out": "Переданы права владельца CRM",
                 "telegram_enabled": "Включены коды входа в Telegram", "telegram_changed": "Изменён получатель кодов Telegram",
                 "telegram_disabled": "Отключены коды входа в Telegram",
                 "telegram_recovery_codes": "Выпущены новые резервные коды"}
AI_AGENTS = {"all": "Общее управление", "consultant": "Консультант", "complaints": "Жалобы",
             "review_answers": "Ответы на отзывы", "question_answers": "Ответы на вопросы"}


def get_journal_db():
    with SessionLocal() as db:
        yield db


def _column(expr):
    return literal(expr) if expr is None or isinstance(expr, str) else expr


def _event(key, module, model, stamp, *, account=None, actor=None, system=False, detail=None,
           result="saved", target=None, related=None, primary_key=None):
    """Project only fixed metadata and IDs. A nullable historical actor remains unattributed."""
    at = _column(actor)
    if system is True:
        who = literal("system")
    elif system is False:
        who = case((at.is_not(None), "employee"), else_="unknown")
    else:
        who = case((system, "system"), (at.is_not(None), "employee"), else_="unknown")
    return select(
        literal(key).label("source"), (model.id if primary_key is None else primary_key).label("seq"),
        stamp.label("at"), _column(module).label("module"),
        _column(account).label("account"), who.label("who"), at.label("actor"),
        _column(detail).label("detail"), _column(result).label("result"),
        cast(_column(target), String).label("target"), _column(related).label("related"),
    ).where(stamp.is_not(None))


def _journal():
    msg, read, note = Message, ChatUnreadInterval, ChatNote
    revision, case_log, setting = ManagerReportRevision, ReturnActionLog, AISettingChange
    classification, threshold = NegativeReviewClassificationRevision, NegativeThresholdChange
    observation, sync, fg = InternalWbObservation, SyncLog, SellerFeedbackHistory
    access = UserAccessEvent
    receipt, incident = ChatSendReceipt, InfrastructureIncident
    policy, work = AIUnavailablePolicyChange, AIWorkItem
    same_chat = and_(receipt.account_id == Chat.account_id, receipt.wb_chat_id == Chat.wb_chat_id)
    same_message = and_(receipt.message_id == msg.id, Chat.id == msg.chat_id, msg.account_id == receipt.account_id,
                        msg.sender == "seller", msg.delivery_status == "sent")
    sent_receipt = select(receipt.request_id).where(same_chat, same_message, receipt.status == "sent").exists()
    # Historical return logs store the authenticated CRM actor in a typed JSON slot.
    # Resolve only a positive integer pointing to a CRM user. This also tolerates pre-migration invalid JSON.
    raw = case((func.json_valid(case_log.response_json) == 1, case_log.response_json), else_="{}")
    uid = func.json_extract(raw, "$.actor_user_id")
    actor = case((and_(func.json_type(raw, "$.actor_user_id") == "integer", uid > 0),uid))
    queries = [
        _event("message", "chats", msg, msg.occurred_at, account=msg.account_id, actor=msg.actor_user_id,
               result="sent", target=msg.chat_id).join(Chat, and_(Chat.id == msg.chat_id, Chat.account_id == msg.account_id))
        .where(Chat.is_demo.is_(False), msg.sender == "seller", msg.delivery_status == "sent", ~sent_receipt,
               or_(msg.actor_user_id.is_not(None), msg.wb_event_id.like("local-" + msg.account_id + "-" + cast(msg.chat_id, String) + "-%"))),
        _event("chat_send", "chats", receipt, receipt.updated_at, account=receipt.account_id,
               actor=func.coalesce(receipt.actor_user_id, msg.actor_user_id), result=receipt.status, target=Chat.id,
               primary_key=func.json_array(receipt.account_id, receipt.wb_chat_id, receipt.request_id))
        .select_from(receipt).outerjoin(Chat,same_chat).outerjoin(msg,and_(same_message,receipt.status == "sent"))
        .where(or_(Chat.id.is_(None),Chat.is_demo.is_(False))),
        _event("read", "chats", read, read.closed_at, account=read.account_id, actor=read.reader_user_id, target=read.chat_id),
        _event("note", "chats", note, note.updated_at, account=note.account_id, target=note.chat_id),
        _event("report", "reports", revision, revision.created_at, account=revision.account_id, actor=revision.actor_user_id,
               system=revision.event.in_(("legacy_baseline", "legacy_import", "report_follow_up_opened",
                                          "report_follow_up_updated")), detail=revision.event,
               target=revision.report_id, related=revision.operation_id),
        _event("period_note", "reports", ReportPeriodNote, ReportPeriodNote.updated_at,
               account=func.nullif(ReportPeriodNote.account_scope, "all"), actor=ReportPeriodNote.author_id),
        _event("return", "returns", case_log, func.coalesce(case_log.completed_at, case_log.requested_at),
               account=case_log.account_id, actor=actor, result=case_log.status, target=case_log.request_number,
               related=case_log.return_snapshot_id),
        _event("classification", "negative", classification, classification.changed_at, account=classification.account_id,
               actor=classification.actor_user_id, target=classification.feedback_id),
        _event("reason", "negative", NegativeReason, NegativeReason.created_at, actor=NegativeReason.created_by_user_id,
               primary_key=NegativeReason.code),
        _event("review_version", "reviews", ReviewVersion, ReviewVersion.captured_at, account=ReviewSnapshot.account_id,
               target=ReviewSnapshot.feedback_id, system=True).select_from(ReviewVersion)
        .join(ReviewSnapshot, ReviewSnapshot.id == ReviewVersion.review_id),
        _event("threshold", "negative", threshold, threshold.effective_at, account=threshold.account_id, actor=threshold.actor_user_id),
        _event("ai", "ai_settings", setting, setting.changed_at, account=setting.account_id, actor=setting.actor_user_id,
               detail=setting.agent, result=case((setting.after_enabled.is_(True), "enabled"), else_="disabled")),
        _event("ai_policy", "ai_settings", policy, policy.changed_at, account=policy.account_id,
               actor=policy.actor_user_id, detail=policy.agent, result=func.coalesce(policy.after_mode,
                    case((policy.scope == "account", "inherit"), else_="unset"))),
        _event("ai_work", "ai_settings", work, work.created_at, account=work.account_id,
               actor=work.created_by, detail=work.agent, result=work.initial_status),
        _event("ai_work_close", "ai_settings", work, work.resolved_at, account=work.account_id,
               actor=work.resolved_by, detail=work.agent, result="work_closed"),
        _event("sync", "sync", sync, func.coalesce(sync.finished_at, sync.started_at), account=sync.account_id,
               system=True, result=sync.status),
        _event("capture", "capture", observation, observation.observed_at, account=observation.account_id, system=True, result="observed"),
        _event("fg", "fg", fg, fg.observed_at, account=fg.account_id, system=True),
        _event("access", "access", access, access.occurred_at, actor=access.actor_user_id,
               detail=access.action, related=access.subject_user_id),
        _event("incident_open","infrastructure",incident,incident.first_seen_at,account=incident.account_id,
               detail=incident.issue_code,related=incident.component,result="opened",system=True),
        _event("incident_close","infrastructure",incident,incident.resolved_at,account=incident.account_id,
               detail=incident.issue_code,related=incident.component,result="resolved",system=True),
    ]
    for model, key, stamp, author, status in (
        (ReplyDraft, "draft", ReplyDraft.updated_at, ReplyDraft.updated_by_user_id, "saved"),
        (ReplyActionLog, "reply", ReplyActionLog.updated_at, ReplyActionLog.actor_user_id, ReplyActionLog.status),
    ):
        module = case((model.kind == "question", "questions"), else_="reviews")
        queries.append(_event(key, module, model, stamp, account=model.account_id, actor=author, result=status,
                              target=model.source_id).where(model.kind.in_(("review", "question"))))
    events = union_all(*queries).subquery()
    c = events.c
    who = case((c.who == "system","system"),(User.id.is_not(None),"employee"),else_="unknown")
    return select(c.source,c.seq,c.at,c.module,c.account,who.label("who"),User.id.label("actor"),
                  c.detail,c.result,c.target,c.related).select_from(events).outerjoin(User,User.id == c.actor).subquery()


def _safe_key(value):
    return bool(value and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9. /:_-]{0,179}", value))


def _source_links(db, rows):
    result = {}
    for kind, model, attr, param in (
        ("reviews", ReviewSnapshot, ReviewSnapshot.feedback_id, "feedback_id"),
        ("questions", QuestionSnapshot, QuestionSnapshot.question_id, "question_id"),
        ("returns", ReturnSnapshot, ReturnSnapshot.request_number, "request_number"),
    ):
        candidates = [r for r in rows if (r.module == kind or kind == "reviews" and r.source == "classification")
                      and _safe_key(r.target)]
        if not candidates:
            continue
        keys = {(r.account, r.target) for r in candidates}
        verified = {(a, k): pk for a,k,pk in db.execute(select(model.account_id, attr, model.id)
                    .where(tuple_(model.account_id, attr).in_(keys)))}
        for r in candidates:
            target_id = verified.get((r.account,r.target))
            if target_id is not None and (r.source != "return" or target_id == r.related):
                result[r.source,r.seq] = "/workspace?" + urlencode({"section":kind,"account_id":r.account,param:r.target})
    chat_sources = {"message","chat_send","read","note"}
    chats = {(r.account, int(r.target)) for r in rows if r.source in chat_sources and r.target}
    verified_chats = set(db.execute(select(Chat.account_id,Chat.id).where(
        tuple_(Chat.account_id, Chat.id).in_(chats), Chat.is_demo.is_(False)))) if chats else set()
    reports = {(r.account,int(r.target)) for r in rows if r.source == "report" and r.target}
    verified_reports = {(a,n):c for a,n,c in db.execute(select(ManagerReport.account_id,ManagerReport.id,Chat.id)
        .join(Chat, and_(Chat.id == ManagerReport.chat_id, Chat.account_id == ManagerReport.account_id))
        .where(tuple_(ManagerReport.account_id,ManagerReport.id).in_(reports), Chat.is_demo.is_(False)))} if reports else {}
    operations = {(r.account,int(r.target),r.related) for r in rows if r.source == "report" and r.related}
    op = ManagerReportOperation
    verified_operations = set(db.execute(select(op.account_id,op.report_id,op.id)
        .where(tuple_(op.account_id,op.report_id,op.id).in_(operations)))) if operations else set()
    for r in rows:
        if r.source in chat_sources and r.target and (r.account,int(r.target)) in verified_chats:
            result[r.source,r.seq] = "/?" + urlencode({"account_id":r.account,"chat_id":r.target})
        elif r.source == "report" and (r.account,int(r.target)) in verified_reports:
            params = {"account_id":r.account,"chat_id":verified_reports[r.account,int(r.target)],"report_id":r.target}
            if (r.account,int(r.target),r.related) in verified_operations:
                params["operation_id"] = r.related
            result[r.source,r.seq] = "/?" + urlencode(params)
    return result


def _link_allowed(href: str, principal: Principal) -> bool:
    """A journal link only leads to a section the viewer may open."""
    if href.startswith("/workspace?"):
        return parse_qs(href.split("?", 1)[1]).get("section", [""])[0] in principal.permissions
    return "chats" in principal.permissions


def _item(row, links):
    action = ACTIONS[row.source]
    outcome = RESULTS.get(row.result, "Статус не распознан")
    if row.source == "report":
        action = REPORT_EVENTS.get(row.detail, action)
    elif row.source == "access":
        action = ACCESS_EVENTS.get(row.detail, action)
        if row.related is not None:
            outcome = f"Учётная запись №{row.related}"
    elif row.source in {"ai", "ai_policy", "ai_work", "ai_work_close"} and row.detail in AI_AGENTS:
        action += " · " + AI_AGENTS[row.detail]
    elif row.source == "return" and row.result == "success":
        outcome = RESULTS["accepted_unverified"]
    elif row.source in {"incident_open","incident_close"}:
        action = ISSUES.get(row.detail, action)
        component = SOURCE_LABELS.get(row.related) or QUEUE_LABELS.get(row.related)
        if component:
            action += " · " + component
    at = row.at
    utc = at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at.astimezone(timezone.utc)
    # Reason codes and compound receipt keys can contain user input or external chat IDs.
    seq = hashlib.sha256(row.seq.encode()).hexdigest()[:24] if row.source in {"reason","chat_send"} else row.seq
    return {"id": f"{row.source}-{seq}", "at": utc.isoformat().replace("+00:00","Z"),
            "module":row.module, "module_label":MODULES[row.module], "account_id":row.account,
            "actor_kind":row.who, "actor_id":row.actor if row.who == "employee" else None,
            "actor_label":f"Сотрудник №{row.actor}" if row.who == "employee" else ACTORS[row.who],
            "action":action, "result":outcome, "href":links.get((row.source,row.seq))}


@router.get("/api/operations/activity")
def activity(
    db: Annotated[Session, Depends(get_journal_db)], principal: Annotated[Principal, Depends(require_operations_access)],
    account_id: str = "all", module: str = "all", actor: str = "all",
    page: Annotated[int, Query(ge=1)] = 1, page_size: Annotated[int, Query(ge=1,le=100)] = 30,
):
    if module != "all" and module not in MODULES or actor != "all" and actor not in ACTORS:
        raise HTTPException(422, "Неизвестный фильтр журнала")
    accounts = select(Account.id).where(enabled_account_filter(get_settings().active_account_ids))
    journal = _journal()
    if account_id == "all":
        filters = [or_(journal.c.account.is_(None),journal.c.account.in_(accounts))]
    elif account_id == "global":
        filters = [journal.c.account.is_(None)]
    else:
        if not db.scalar(accounts.where(Account.id == account_id)):
            raise HTTPException(404, "Кабинет не найден или отключён")
        filters = [journal.c.account == account_id]
    if module != "all":
        filters.append(journal.c.module == module)
    if actor != "all":
        filters.append(journal.c.who == actor)
    total = db.scalar(select(func.count()).select_from(journal).where(*filters)) or 0
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, pages)
    rows = db.execute(select(journal).where(*filters).order_by(journal.c.at.desc(),journal.c.source,journal.c.seq.desc())
                      .offset((page-1)*page_size).limit(page_size)).all()
    links = {key: href for key, href in _source_links(db, rows).items() if _link_allowed(href, principal)}
    return {"items":[_item(r, links) for r in rows],"total":total,"page":page,"pages":pages,"page_size":page_size,
            "has_more":page < pages,"modules":[{"value":v,"label":k} for v,k in MODULES.items()],
            "actors":[{"value":v,"label":k} for v,k in ACTORS.items()],
            "scope":"Сохранённые события активных кабинетов и общие изменения CRM. Черновики, заметки и попытки "
                    "отправки показывают последнее сохранённое состояние. Для AI видны настройки, запросы "
                    "черновиков и ручное закрытие локальных задач."}
