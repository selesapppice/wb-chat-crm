"""Staff work created locally when a requested AI draft cannot run."""
from typing import Annotated, Literal
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from .ai_settings import DbSession, _configuration, _iso, _key, _writer
from .models import AIUnavailablePolicyChange, AIWorkItem, AIWorkRequest, utcnow
from .user_auth import require_permission
from .workspace_modules import _account_scope, _verified_reply_source

router = APIRouter()
TARGETS = {"review_answers": ("review", "reviews", "feedback_id"),
           "question_answers": ("question", "questions", "question_id")}
LABELS = {"paused_unavailable": "Генерация приостановлена. Черновик не создан.",
          "needs_employee": "Требуется ответ сотрудника. Черновик не создан.",
          "resolved": "Локальная задача закрыта сотрудником."}


class Cabinet(BaseModel):
    account_id: str = Field(min_length=1, max_length=40)


class DraftRequest(Cabinet):
    agent: Literal["review_answers", "question_answers"]
    source_id: str = Field(min_length=1, max_length=180)
    request_id: UUID | None = None


def _item(row):
    _, section, param = TARGETS[row.agent]
    status = "resolved" if row.resolved_at is not None else row.initial_status
    return {"id": row.id, "account_id": row.account_id, "agent": row.agent, "source_id": row.source_id,
            "status": status, "label": LABELS[status], "created_at": _iso(row.created_at),
            "created_by": row.created_by, "resolved_at": _iso(row.resolved_at), "resolved_by": row.resolved_by,
            "href": "/workspace?" + urlencode({"section": section, "account_id": row.account_id, param: row.source_id})}


@router.post("/api/ai-work/draft")
def request_draft(body: DraftRequest, request: Request, db: DbSession):
    principal = _writer(request, db)
    require_permission(request, TARGETS[body.agent][1])
    _verified_reply_source(db, body.account_id, TARGETS[body.agent][0], body.source_id)
    token = str(body.request_id) if body.request_id else None
    receipt = db.get(AIWorkRequest, token) if token else None
    if receipt:
        row = db.get(AIWorkItem, receipt.item_id)
        if (receipt.actor_id, row.account_id, row.agent, row.source_id) != (
                principal.id, body.account_id, body.agent, body.source_id):
            raise HTTPException(409, "Номер попытки уже использован для другого запроса")
        return _item(row)
    _, accounts, _ = _configuration(db)
    cabinet = next((a for a in accounts if a["id"] == body.account_id), None)
    if not cabinet or not cabinet["effective_by_settings"][body.agent]:
        raise HTTPException(409, "Агент AI выключен в настройках кабинета или всей CRM")
    row = db.scalar(select(AIWorkItem).where(
        AIWorkItem.account_id == body.account_id, AIWorkItem.agent == body.agent,
        AIWorkItem.source_id == body.source_id, AIWorkItem.resolved_at.is_(None)))
    if row is None:
        policy = AIUnavailablePolicyChange
        mode = None
        for key in (_key("account", body.account_id, body.agent), _key("global", None, body.agent)):
            mode = db.scalar(select(policy.after_mode).where(policy.key == key).order_by(policy.id.desc()).limit(1))
            if mode:
                break
        row = AIWorkItem(account_id=body.account_id, agent=body.agent, source_id=body.source_id,
                         created_by=principal.id, initial_status="needs_employee" if mode == "handoff" else "paused_unavailable")
        db.add(row)
        db.flush()
    if token:
        db.add(AIWorkRequest(request_id=token, actor_id=principal.id, item_id=row.id))
    db.commit()
    return _item(row)


@router.get("/api/ai-work")
def list_work(request: Request, db: DbSession, account_id: str,
              state: Literal["open", "resolved"] = "open", page: Annotated[int, Query(ge=1)] = 1,
              page_size: Annotated[int, Query(ge=1, le=100)] = 20):
    principal = require_permission(request, "questions", "reviews")
    condition = AIWorkItem.resolved_at.is_(None) if state == "open" else AIWorkItem.resolved_at.is_not(None)
    agents = [agent for agent, (_, section, _) in TARGETS.items() if section in principal.permissions]
    filters = (AIWorkItem.account_id.in_(_account_scope(db, account_id)), AIWorkItem.agent.in_(agents), condition)
    total = db.scalar(select(func.count()).select_from(AIWorkItem).where(*filters)) or 0
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, pages)
    rows = db.scalars(select(AIWorkItem).where(*filters).order_by(AIWorkItem.id.desc())
                      .offset((page - 1) * page_size).limit(page_size))
    return {"items": [_item(row) for row in rows], "page": page, "pages": pages,
            "page_size": page_size, "total": total}


@router.post("/api/ai-work/{item_id}/resolve")
def resolve(item_id: int, body: Cabinet, request: Request, db: DbSession):
    principal = _writer(request, db)
    _account_scope(db, body.account_id)
    row = db.scalar(select(AIWorkItem).where(AIWorkItem.id == item_id, AIWorkItem.account_id == body.account_id))
    if row is None:
        raise HTTPException(404, "Задача не найдена в этом кабинете")
    require_permission(request, TARGETS[row.agent][1])
    if row.resolved_at is None:
        row.resolved_at, row.resolved_by = utcnow(), principal.id
    db.commit()
    return _item(row)
