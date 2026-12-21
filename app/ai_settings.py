"""Local AI controls and audit. No AI provider or WB action is called here."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Literal
import os
from pathlib import Path

from .config import get_settings

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from .database import SessionLocal
from .models import Account, AISetting, AISettingChange, AIUnavailablePolicyChange, utcnow
from .request_guard import require_own_page
from .user_auth import Principal, owner_admin


router = APIRouter()

AGENTS = (
    ("complaints", "Автоматические жалобы"),
    ("review_answers", "Ответы на отзывы"),
    ("question_answers", "Ответы на вопросы"),
    ("consultant", "Консультант сотрудника"),
)
AGENT_IDS = {agent_id for agent_id, _ in AGENTS}
SETTING_IDS = {"all", *AGENT_IDS}
# Scheduled/batch execution remains disabled, independently of manual drafts.
EXECUTOR_CONNECTED = False


def get_ai_db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


DbSession = Annotated[Session, Depends(get_ai_db)]


class AISettingUpdate(BaseModel):
    scope: Literal["global", "account"]
    account_id: str | None = None
    agent: Literal["all", "complaints", "review_answers", "question_answers", "consultant"]
    enabled: bool
    expected_revision: int | None = Field(default=None, ge=0)


class PolicyUpdate(BaseModel):
    scope: Literal["global", "account"]
    account_id: str | None = None
    agent: Literal["complaints", "review_answers", "question_answers", "consultant"]
    mode: Literal["pause", "handoff"] | None
    expected_revision: int = Field(ge=0)


def _key(scope: str, account_id: str | None, agent: str) -> str:
    return f"global.{agent}" if scope == "global" else f"account.{account_id}.{agent}"


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    aware = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return aware.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _local_write(request: Request) -> None:
    require_own_page(request)


def manual_drafts():
    return (os.name == "posix" and os.environ.get("CRM_MANUAL_DRAFTS") == "1"
            and not get_settings().demo_mode)


def _manual_default(agent):
    return manual_drafts() and agent in {"all", "consultant", "review_answers", "question_answers"}


def _configuration(db: Session, *, manual=False):
    accounts = db.scalars(select(Account).where(Account.enabled.is_(True)).order_by(Account.name)).all()
    settings = list(db.execute(select(AISetting.key, AISetting.enabled, AISetting.updated_at)))
    rows = {key: bool(enabled) for key, enabled, _ in settings}
    global_values = {agent: rows.get(_key("global", None, agent), manual and _manual_default(agent)) for agent in SETTING_IDS}
    account_views = []
    for account in accounts:
        values = {agent: rows.get(_key("account", account.id, agent), manual and _manual_default(agent)) for agent in SETTING_IDS}
        effective = {
            agent: bool(global_values["all"] and global_values[agent] and values["all"] and values[agent])
            for agent in AGENT_IDS
        }
        account_views.append({"id": account.id, "name": account.name,
                              "enabled": values, "effective_by_settings": effective,
                              "operational": {agent: EXECUTOR_CONNECTED and effective[agent] for agent in AGENT_IDS}})
    return global_values, account_views, {key: updated for key, _, updated in settings}


def local_ai_availability(db: Session, account_ids=None):
    _, accounts, times = _configuration(db)
    requested, dates = [], []
    for account in accounts:
        cabinet = account["id"]
        if account_ids is not None and cabinet not in account_ids:
            continue
        for agent, label in AGENTS:
            if account["effective_by_settings"][agent]:
                requested.append({"account_id": cabinet, "agent": agent, "label": label})
                gates = (_key("global", None, "all"), _key("global", None, agent),
                         _key("account", cabinet, "all"), _key("account", cabinet, agent))
                dates.append(max(times[key] for key in gates))
    status = "connected" if EXECUTOR_CONNECTED else "unavailable" if requested else "not_connected"
    labels = {"connected": "Исполнитель AI подключён", "unavailable": "AI включён в настройках, исполнитель не подключён",
              "not_connected": "Исполнитель AI не подключён"}
    return {"status": status, "label": labels[status], "connected": EXECUTOR_CONNECTED,
            "requested": requested, "requested_count": len(requested), "requested_since": min(dates, default=None)}


def _view(db: Session, principal: Principal | None) -> dict:
    manual = manual_drafts()
    allowed = None
    sol_online = False
    if manual:
        from .draft_transport import SOL_SOCKET, SOCKET, exchange
        sol_online = SOL_SOCKET.is_socket()
    if manual and SOCKET.is_socket():
        try:
            allowed = exchange({"op": "scope"}).get("accounts")
        except OSError:
            pass
    online = isinstance(allowed, list)
    global_values, account_views, _ = _configuration(db, manual=manual)
    if manual:
        for cabinet in account_views:
            cabinet["manual_only"] = True
            cabinet["eligible"] = online and cabinet["id"] in allowed
            # Sol v2 has no scope method. Only lookup on a review can confirm eligibility.
            cabinet["review_lookup"] = sol_online and cabinet["id"] != "zhelezoglo"
            cabinet["operational"] = {
                k: v and (cabinet["review_lookup"] if k == "review_answers"
                          else cabinet["eligible"] and k != "complaints")
                for k, v in cabinet["effective_by_settings"].items()
            }
    revisions = dict(db.execute(select(AISettingChange.key, func.max(AISettingChange.id))
                                .group_by(AISettingChange.key)).all())
    for cabinet in [None, *(item["id"] for item in account_views)]:
        for agent in SETTING_IDS:
            revisions.setdefault(_key("account" if cabinet else "global", cabinet, agent), 0)
    policy = AIUnavailablePolicyChange
    latest = select(func.max(policy.id)).group_by(policy.key)
    current = {row.key: row for row in db.scalars(select(policy).where(policy.id.in_(latest)))}
    def policy_view(scope, cabinet, agent, inherited=None):
        row = current.get(_key(scope, cabinet, agent))
        mode = row.after_mode if row else None
        return {"mode": mode, "revision": row.id if row else 0, "effective_mode": mode or inherited}

    global_policy = {a: policy_view("global", None, a) for a in AGENT_IDS}
    policies = {c["id"]: {a: policy_view("account", c["id"], a, global_policy[a]["mode"])
                           for a in AGENT_IDS} for c in account_views}
    history = []
    for model, event, attribute in ((AISettingChange, "enabled", "enabled"),
                                    (policy, "unavailable_policy", "mode")):
        for change in db.scalars(select(model).order_by(model.id.desc()).limit(30)):
            history.append({"id": change.id, "event_type": event, "scope": change.scope,
                            "account_id": change.account_id, "agent": change.agent,
                            "before_" + attribute: getattr(change, "before_" + attribute),
                            "after_" + attribute: getattr(change, "after_" + attribute),
                            "actor_user_id": change.actor_user_id, "actor_name": change.actor_name,
                            "changed_at": _iso(change.changed_at)})
    history.sort(key=lambda entry: (entry["changed_at"], entry["id"]), reverse=True)
    return {
        "manual_only": manual,
        "connected": online or sol_online or EXECUTOR_CONNECTED,
        "connection_status": ("Сол · отзывы. Вопросы и чаты · по подтверждению" if sol_online and online else
                              "Сол · доступность проверяется в отзыве" if sol_online else
                              "Вопросы и чаты · подготовка черновиков" if online else
                              "AI-контур подключён" if EXECUTOR_CONNECTED else "AI-контур ещё не подключён к этой CRM"),
        "editable": owner_admin(principal),
        "signed_in": principal is not None,
        "agents": [{"id": agent, "name": label} for agent, label in AGENTS],
        "global": global_values,
        "accounts": account_views,
        "history": history[:30], "revisions": revisions,
        "unavailable_policy": {"global": global_policy, "accounts": policies},
    }


@router.get("/api/ai-settings")
def ai_settings(request: Request, db: DbSession):
    return _view(db, getattr(request.state, "auth_user", None))


def _writer(request: Request, db: Session, *, owner_only: bool = False):
    _local_write(request)
    principal: Principal | None = getattr(request.state, "auth_user", None)
    if principal is None:
        raise HTTPException(403, "setup_required")
    if owner_only and not owner_admin(principal):
        raise HTTPException(403, "Общие настройки AI меняет только владелец CRM")
    # All local requests obtain their own session. Serialize the read/compare/write on SQLite.
    if db.get_bind().dialect.name == "sqlite":
        db.execute(text("BEGIN IMMEDIATE"))
    return principal


def _cabinet(db, body):
    if body.scope == "global":
        if body.account_id:
            raise HTTPException(422, "account_not_allowed_for_global")
        account_id = None
    else:
        account_id = (body.account_id or "").strip()
        account = db.get(Account, account_id) if account_id else None
        if account is None or not account.enabled:
            raise HTTPException(404, "account_not_found")
    return account_id


def _check_revision(expected, found):
    if expected is not None and expected != (found or 0):
        raise HTTPException(409, "Настройка изменилась. Обновите её и повторите выбор.")


@router.patch("/api/ai-settings")
def update_ai_setting(body: AISettingUpdate, request: Request, db: DbSession):
    principal = _writer(request, db, owner_only=True)
    account_id = _cabinet(db, body)
    key = _key(body.scope, account_id, body.agent)
    setting = db.get(AISetting, key)
    before = bool(setting.enabled) if setting else _manual_default(body.agent)
    if before != body.enabled:
        _check_revision(body.expected_revision, db.scalar(
            select(func.max(AISettingChange.id)).where(AISettingChange.key == key)))
        now = utcnow()
        if setting is None:
            setting = AISetting(key=key, enabled=body.enabled, actor_user_id=principal.id, updated_at=now)
            db.add(setting)
        else:
            setting.enabled = body.enabled
            setting.actor_user_id = principal.id
            setting.updated_at = now
        db.add(AISettingChange(
            key=key, scope=body.scope, account_id=account_id, agent=body.agent,
            before_enabled=before, after_enabled=body.enabled,
            actor_user_id=principal.id, actor_name=principal.display_name, changed_at=now,
        ))
    db.commit()
    return _view(db, principal)


@router.patch("/api/ai-settings/unavailable")
def update_policy(body: PolicyUpdate, request: Request, db: DbSession):
    principal = _writer(request, db, owner_only=True)
    account_id = _cabinet(db, body)
    key = _key(body.scope, account_id, body.agent)
    model = AIUnavailablePolicyChange
    current = db.scalar(select(model).where(model.key == key).order_by(model.id.desc()).limit(1))
    before = current.after_mode if current else None
    if before != body.mode:
        _check_revision(body.expected_revision, current.id if current else 0)
        db.add(model(key=key, scope=body.scope, account_id=account_id, agent=body.agent,
                     before_mode=before, after_mode=body.mode, actor_user_id=principal.id,
                     actor_name=principal.display_name))
    db.commit()
    return _view(db, principal)
