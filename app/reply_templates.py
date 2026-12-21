"""Editable quick replies shared across the department, cabinet, or one CRM user."""
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .account_registry import LEGACY_ACCOUNT_IDS, is_enabled_account
from .models import ReplyTemplate
from .user_auth import Principal


TemplateKind = Literal["chat", "question", "return"]
KIND_PERMISSIONS = {"chat": ("chats",), "question": ("questions",), "return": ("returns", "chats")}


class NewReplyTemplate(BaseModel):
    scope: Literal["personal", "cabinet", "department"]
    kind: TemplateKind = "chat"
    title: str = Field(min_length=1, max_length=40)
    text: str = Field(min_length=1, max_length=1000)
    client_key: str = Field(min_length=1, max_length=96, pattern=r"^[a-zA-Z0-9._:-]+$")


def _account(db: Session, account_id: str) -> None:
    if not is_enabled_account(db, account_id, LEGACY_ACCOUNT_IDS):
        raise HTTPException(404, "Кабинет не найден")


def _check_kind(actor: Principal | None, kind: TemplateKind) -> None:
    if actor is not None and not any(actor.can(permission) for permission in KIND_PERMISSIONS[kind]):
        raise HTTPException(403, "Нет доступа к этому виду шаблонов")


def _can_manage(row: ReplyTemplate, actor: Principal | None) -> bool:
    if actor is None:
        return False
    return row.creator_id == actor.id if row.scope == "personal" else actor.can("templates.shared")


def _payload(row, actor):
    return {"id": row.id, "scope": row.scope, "kind": row.kind, "title": row.title, "text": row.text,
            "account_id": row.account_id, "can_manage": _can_manage(row, actor)}


def template_list(db: Session, account_id: str, actor: Principal | None, kind: TemplateKind = "chat"):
    _check_kind(actor, kind)
    _account(db, account_id)
    visible = [and_(ReplyTemplate.scope == "cabinet", ReplyTemplate.account_id == account_id)]
    if kind == "chat":
        visible.append(ReplyTemplate.scope == "department")
        if actor:
            visible.append(and_(ReplyTemplate.scope == "personal", ReplyTemplate.creator_id == actor.id))
    rows = db.scalars(select(ReplyTemplate).where(ReplyTemplate.kind == kind, or_(*visible)).order_by(ReplyTemplate.id))
    return {"templates": [_payload(row, actor) for row in rows], "authenticated": actor is not None,
            "can_manage_shared": actor is not None and actor.can("templates.shared")}


def create_template(db: Session, account_id: str, actor: Principal | None, body: NewReplyTemplate):
    _check_kind(actor, body.kind)
    _account(db, account_id)
    if actor is None or (body.scope != "personal" and not actor.can("templates.shared")):
        raise HTTPException(403, "Недостаточно прав для этого шаблона")
    if body.kind != "chat" and body.scope != "cabinet":
        raise HTTPException(422, "Такой шаблон сохраняется в выбранном кабинете")
    title, text = body.title.strip(), body.text.strip()
    if not title or not text:
        raise HTTPException(422, "Заполните название и текст шаблона")
    cabinet = account_id if body.scope == "cabinet" else None
    key = select(ReplyTemplate).where(ReplyTemplate.creator_id == actor.id,
                                      ReplyTemplate.client_key == body.client_key)
    row = db.scalar(key)
    if row is None:
        row = ReplyTemplate(scope=body.scope, kind=body.kind, account_id=cabinet, creator_id=actor.id,
                            client_key=body.client_key, title=title, text=text)
        db.add(row)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            row = db.scalar(key)
            if row is None:
                raise
    if (row.scope, row.kind, row.account_id, row.title, row.text) != (body.scope, body.kind, cabinet, title, text):
        raise HTTPException(409, "Шаблон с этим идентификатором уже существует")
    return _payload(row, actor)


def delete_template(db: Session, account_id: str, actor: Principal | None, template_id: int, kind: TemplateKind = "chat"):
    _check_kind(actor, kind)
    _account(db, account_id)
    row = db.get(ReplyTemplate, template_id)
    if row is None or row.kind != kind or (row.scope == "cabinet" and row.account_id != account_id):
        raise HTTPException(404, "Шаблон не найден")
    if not _can_manage(row, actor):
        raise HTTPException(403, "Недостаточно прав для этого шаблона")
    db.delete(row)
    db.commit()
    return {"ok": True}
