"""Seller decisions on an exact, account-scoped WB buyer return application."""
from __future__ import annotations

import json
from datetime import timezone
from typing import Any, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import exists, insert, literal, select, text
from sqlalchemy.orm import Session
from .wb_rate_limits import WBQuotaWait, wb_quota_tier

from .config import Settings
from .cabinet_write_policy import require_allowed
from .account_registry import is_enabled_account, paired_supplier_id
from .models import ReturnActionLog, ReturnSnapshot, utcnow
from .return_f12 import official_return_json
from .restore_protection import check_external_send
from .user_auth import Principal
from .wb_case_client import WBCaseClient, WBCaseHTTPError
from .wb_token_identity import TokenIdentityError, require_return_write_access


class ReturnDecisionBody(BaseModel):
    restore_epoch: UUID | None = None
    decision: Literal["approve", "reject"]
    action_code: str = Field(min_length=1, max_length=80)
    comment: str = Field(default="", max_length=1000)
    confirmation: str = Field(min_length=1, max_length=180)


# GET /api/v1/claims, claims[].actions. confirmreturngoodcc1 is a physical receipt,
# not an approval or refusal of a return application.
OPTIONS = {
    "approve1": ("approve", "Одобрить с проверкой брака на складе WB"),
    "approve2": ("approve", "Одобрить и забрать товар"),
    "autorefund1": ("approve", "Вернуть деньги покупателю без возврата товара"),
    "approvecc1": ("approve", "Одобрить возврат товара в магазин продавца"),
    "reject1": ("reject", "Отклонить — брак не обнаружен"),
    "reject2": ("reject", "Отклонить и попросить добавить фото или видео"),
    "reject3": ("reject", "Отклонить и направить в сервисный центр"),
    "rejectcustom": ("reject", "Отклонить со своим комментарием"),
}


def _raw(value: str | None) -> dict:
    try:
        data = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def decision_options(raw: dict, archived: bool) -> list[dict]:
    status = raw.get("status")
    # A claim from is_archive=false is under review. Older snapshots may omit
    # its numeric status; an explicit conflicting status always takes precedence.
    if not (status is None and not archived) and (type(status) is not int or status != (1 if archived else 0)):
        return []
    actions = raw.get("actions")
    if not isinstance(actions, list):
        return []
    offered = dict.fromkeys(code for code in actions if isinstance(code, str) and code in OPTIONS)
    return [
        {"code": code, "label": OPTIONS[code][1], "decision": OPTIONS[code][0],
         "comment_allowed": code in {"rejectcustom", "approvecc1"}, "comment_required": code == "rejectcustom"}
        for code in offered if not archived or OPTIONS[code][0] == "approve"
    ]


def find_snapshot(db: Session, settings: Settings, account_id: str, request_number: str) -> ReturnSnapshot:
    if not is_enabled_account(db, account_id, settings.active_account_ids):
        raise HTTPException(404, "Кабинет не найден или отключён")
    snapshot = db.scalar(select(ReturnSnapshot).where(
        ReturnSnapshot.account_id == account_id, ReturnSnapshot.request_number == request_number,
    ))
    if snapshot is None:
        raise HTTPException(404, "Заявка не найдена в этом кабинете")
    return snapshot


def _write_token(db: Session, settings: Settings, account_id: str, principal: Principal | None) -> str:
    from .services import account_token

    if not principal or not principal.can("returns.decide"):
        raise HTTPException(403, "Нет права «Решения по заявкам на возврат». Обратитесь к владельцу CRM")
    if not is_enabled_account(db, account_id, settings.active_account_ids):
        raise HTTPException(404, "Кабинет не найден или отключён")
    if settings.demo_mode or not settings.allow_return_actions:
        raise HTTPException(403, "Отправка решений по возвратам выключена в настройках CRM")
    require_allowed(db, settings, account_id, "return")
    if settings.wb_returns_api_base_url.rstrip("/") != "https://returns-api.wildberries.ru":
        raise HTTPException(403, "Для решения по заявке нужен официальный адрес API возвратов WB")
    token = account_token(settings, account_id)
    if not token:
        raise HTTPException(403, "Для этого кабинета не настроен токен WB")
    try:
        require_return_write_access(token, paired_supplier_id(db, account_id))
    except TokenIdentityError as exc:
        raise HTTPException(403, "Нужен действующий токен этого кабинета с правом записи в разделе «Возвраты»") from exc
    if wb_quota_tier(token) not in {"personal", "service"}:
        raise HTTPException(409, "Отправка решения недоступна. Чтобы проверить заявку и сразу передать решение в WB, "
                            "нужна подтверждённая повышенная квота запросов для этого кабинета.")
    return token


def _scope(account_id: str, number: str):
    return (ReturnActionLog.account_id == account_id, ReturnActionLog.request_number == number)


def reconcile_return_attempts(db: Session, account_id: str, observations: dict, read_started) -> bool:
    """Reconcile the observed outcome, never attribute an uncertain PATCH to the operator."""
    observations = {key: value for key, value in observations.items() if type(value) is int and value in {1, 2}}
    if not observations:
        return False
    rows = db.scalars(select(ReturnActionLog).where(
        ReturnActionLog.account_id == account_id, ReturnActionLog.request_number.in_(observations),
        ReturnActionLog.status.in_(["accepted_unverified", "success", "indeterminate", "error", "pending"]),
    ))
    changed = False
    for row in rows:
        completed = row.completed_at or row.requested_at
        if completed.replace(tzinfo=completed.tzinfo or timezone.utc) >= read_started:
            continue
        status = observations[row.request_number]
        evidence = _raw(row.response_json)
        row_changed = False
        if row.status in {"accepted_unverified", "success"} and row.action in OPTIONS:
            expected = 2 if OPTIONS[row.action][0] == "approve" else 1
            if status == expected:
                row.status = "verified"
                evidence["wb_status"] = status
                row_changed = True
        if evidence.get("observed_wb_status") != status:
            evidence.update(observed_wb_status=status, observed_at=read_started.isoformat())
            row_changed = True
        if row_changed:
            row.response_json = json.dumps(evidence, ensure_ascii=False)
            changed = True
    return changed


def _receipt(row: ReturnActionLog) -> dict:
    evidence = _raw(row.response_json)

    def timestamp(value):
        return value.replace(tzinfo=value.tzinfo or timezone.utc).isoformat() if value else None

    return {
        "id": row.id, "action": row.action, "label": OPTIONS.get(row.action, ("", row.action))[1],
        "stage": evidence.get("stage"),
        "status": {"success": "accepted_unverified", "error": "indeterminate"}.get(row.status, row.status),
        "requested_at": timestamp(row.requested_at), "completed_at": timestamp(row.completed_at),
        "wb_status": evidence.get("wb_status"), "observed_wb_status": evidence.get("observed_wb_status"),
        "observed_at": evidence.get("observed_at"),
    }


def _prepare(db: Session, snapshot: ReturnSnapshot) -> tuple[dict, str | None, list[dict]]:
    from .return_workspace import claim_status_label

    raw = _raw(snapshot.raw_json)
    archived = raw.get("_crm_archive") is True
    stage = "review"
    if archived:
        stage = "reconsider" if type(raw.get("status")) is int and raw["status"] == 1 else "closed"
    attempts = [_receipt(row) for row in db.scalars(select(ReturnActionLog).where(
        *_scope(snapshot.account_id, snapshot.request_number)
    ).order_by(ReturnActionLog.id.desc()))]
    actions = []
    try:
        valid_id = str(UUID(snapshot.request_number)) == snapshot.request_number.lower()
    except ValueError:
        valid_id = False
    has_stage = type(raw.get("_crm_archive")) is bool or type(raw.get("status")) is int
    if (snapshot.source == "official" and not snapshot.read_only and valid_id and has_stage
            and raw.get("id") == snapshot.request_number):
        actions = decision_options(raw, archived)
    blocked = None
    if any(item["status"] in {"pending", "accepted_unverified", "indeterminate"} for item in attempts):
        blocked = "Предыдущая попытка уже зарегистрирована. Перед повтором нужен подтверждённый итог WB"
    elif any(item["status"] == "verified" and (stage == "review" or item["stage"] == stage
             or OPTIONS.get(item["action"], (None,))[0] != "reject") for item in attempts):
        blocked = "Решение на этом этапе уже подтверждено WB"
    elif snapshot.source != "official":
        blocked = "Для отправки нужна заявка из официального API возвратов WB"
    elif not actions:
        blocked = "Для этой заявки WB не передал доступного решения"
    return {"account_id": snapshot.account_id, "request_number": snapshot.request_number, "status": claim_status_label(snapshot, raw),
            "stage": stage, "source": snapshot.source, "read_only": not bool(actions), "actions": actions,
            "result": attempts[0] if attempts else None, "attempts": attempts}, blocked, attempts


def decision_view(db: Session, snapshot: ReturnSnapshot, settings: Settings, principal: Principal | None) -> dict:
    view, blocked, _ = _prepare(db, snapshot)
    epoch = None
    if not blocked:
        try:
            _write_token(db, settings, snapshot.account_id, principal)
            epoch = check_external_send(db, snapshot.account_id, "return", snapshot.request_number, preparing=True)
        except HTTPException as exc:
            blocked = exc.detail
    return {**view, "enabled": blocked is None, "disabled_reason": blocked, "restore_epoch": epoch}


def _reserve(db: Session, snapshot_id: int, account_id: str, number: str, body: ReturnDecisionBody,
             evidence: dict, previous_id: int) -> int:
    # One conditional SQLite INSERT serializes competing sends, including requests
    # arriving via the chat and workspace endpoints at the same time.
    newer = exists().where(*_scope(account_id, number), ReturnActionLog.id > previous_id)
    values = (account_id, snapshot_id, number, body.action_code, body.comment.strip() or None,
              "pending", json.dumps(evidence), utcnow())
    query = insert(ReturnActionLog).from_select(
        ["account_id", "return_snapshot_id", "request_number", "action", "comment", "status",
         "response_json", "requested_at"], select(*(literal(v) for v in values)).where(~newer),
    ).returning(ReturnActionLog.id)
    audit_id = db.scalar(query)
    if audit_id is None:
        db.rollback()
        raise HTTPException(409, "Другая попытка по этой заявке уже зарегистрирована")
    db.commit()
    return audit_id


async def apply_decision(db: Session, snapshot: ReturnSnapshot, settings: Settings, principal: Principal | None,
                         body: ReturnDecisionBody, client_factory=WBCaseClient) -> dict[str, Any]:
    account_id, number, snapshot_id = snapshot.account_id, snapshot.request_number, snapshot.id
    token = _write_token(db, settings, account_id, principal)
    check_external_send(db, account_id, "return", number, restore_epoch=str(body.restore_epoch) if body.restore_epoch else None)
    view, blocked, attempts = _prepare(db, snapshot)
    if blocked:
        raise HTTPException(409, blocked)
    if body.confirmation != number:
        raise HTTPException(409, "Подтверждение не совпадает с номером заявки")
    option = next((item for item in view["actions"] if item["code"] == body.action_code), None)
    if not option or option["decision"] != body.decision:
        raise HTTPException(422, "Выберите одно из доступных для этой заявки решений WB")
    comment = body.comment.strip()
    missing_comment = option["comment_required"] and not comment
    invalid_comment = comment and (not option["comment_allowed"] or not 10 <= len(comment) <= 1000)
    if missing_comment or invalid_comment:
        raise HTTPException(422, "Комментарий допустим для approvecc1 и обязателен для rejectcustom. Длина от 10 до 1000 символов")
    archived = view["stage"] == "reconsider"
    evidence = {"stage": view["stage"], "actor_user_id": principal.id}
    previous_id = attempts[0]["id"] if attempts else 0
    db.rollback()
    async with client_factory(token, settings.wb_feedbacks_api_base_url, settings.wb_marketplace_api_base_url,
                              settings.wb_returns_api_base_url) as client:
        try:
            fresh = await client.get_return_claim(number, is_archive=archived)
        except WBQuotaWait:
            raise
        except Exception as exc:
            raise HTTPException(502, "Не удалось проверить актуальные действия WB. Решение не отправлено") from exc
        if not fresh or fresh.get("id") != number or option not in decision_options(fresh, archived):
            raise HTTPException(409, "WB больше не подтверждает это действие для выбранной заявки")
        db.rollback()
        if db.get_bind().dialect.name == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        if _write_token(db, settings, account_id, principal) != token:
            raise HTTPException(409, "Токен кабинета изменился. Решение не отправлено")
        audit_id = _reserve(db, snapshot_id, account_id, number, body, evidence, previous_id)
        try:
            await client.answer_return_claim(number, body.action_code, comment)
        except WBQuotaWait as exc:
            audit = db.get(ReturnActionLog, audit_id)
            audit.status = "refused"
            audit.error = "Локальная квота: решение не отправлено."
            audit.completed_at = utcnow()
            db.commit()
            raise exc
        except Exception as exc:
            audit = db.get(ReturnActionLog, audit_id)
            if isinstance(exc, WBCaseHTTPError) and exc.status_code in {400, 401, 402, 403, 429}:
                audit.status = "refused"
                audit.error = f"WB отклонил запрос (HTTP {exc.status_code})"
            else:
                audit.status = "indeterminate"
                audit.error = "WB не подтвердил результат. Повторная отправка заблокирована"
            audit.completed_at = utcnow()
            message = audit.error
            db.commit()
            raise HTTPException(502, message) from exc
        try:
            final = await client.get_return_claim(number, is_archive=True)
        except Exception:
            final = None
    actual_status = final.get("status") if final and final.get("id") == number else None
    verified = type(actual_status) is int and actual_status == (2 if body.decision == "approve" else 1)
    status = "verified" if verified else "accepted_unverified"
    audit = db.get(ReturnActionLog, audit_id)
    audit.status = status
    audit.completed_at = utcnow()
    if type(actual_status) is int:
        evidence["wb_status"] = actual_status
    audit.response_json = json.dumps(evidence)
    if verified:
        snapshot = db.get(ReturnSnapshot, snapshot_id)
        snapshot.status = "Одобрена" if actual_status == 2 else "Отклонена"
        snapshot.read_only = not bool(decision_options(final, True))
        snapshot.raw_json = official_return_json(snapshot, {**final, "_crm_archive": True})
        snapshot.refreshed_at = utcnow()
    db.commit()
    return {"ok": True, "request_number": number, "action": body.action_code, "status": status, "verified": verified}
