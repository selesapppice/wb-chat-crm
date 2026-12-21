"""Prepare-only bridge with per-record, explicitly confirmed manual generation."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Annotated, Literal, Protocol
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import DateTime, ForeignKey, String, Text, select, update
from sqlalchemy.orm import Mapped, mapped_column

from .ai_settings import DbSession, _configuration, _writer, manual_drafts
from .database import Base
from .models import Chat, ReviewSnapshot, utcnow
from .pult_access import require_pult_access
from .request_guard import require_own_page
from .restore_protection import check_external_send, current_restore_epoch
from .review_ai_import import ImportedReviewSuggestion, current_review_digest
from .workspace_modules import _account_scope, _verified_reply_source


router = APIRouter(prefix="/api/pult/ai")
Operation = Literal["review", "question", "chat", "complaint"]
SOL_PREFIX = "sol-v2:"
AGENTS = {"review": ("Сол", "review_answers"), "complaint": ("Луна", "complaints"),
          "question": ("Ответы на вопросы", "question_answers"), "chat": ("Помощник в чате", "consultant")}
DISCONNECTED = "Сервис подготовки черновиков не подключён."
UNCONFIRMED = "Точная связь с записью в кабинете пульта не подтверждена."
UNKNOWN = "Результат запуска неизвестен. Проверьте статус этого задания."


class UnconfirmedDraft(OSError):
    """Only allowlisted reasons from a matched job may cross the provider boundary."""



@dataclass(frozen=True)
class Identity:
    account_id: str
    operation: Operation
    wb_id: str


@dataclass(frozen=True)
class Binding:
    identity: Identity
    rec_id: int  # Source-local id, namespaced by revision. Never used to address a pult form.
    revision: str  # opaque confirmed source revision, also distinguishes newer chat turns

    @property
    def sol(self):
        return self.identity.operation == "review" and self.revision.startswith(SOL_PREFIX)

    def key(self):
        data = ["wb-crm-pult-ai-v1", self.identity.account_id, self.identity.operation,
                self.identity.wb_id, self.rec_id, self.revision]
        return sha256(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class Result:
    binding: Binding
    idempotency_key: str
    status: Literal["pending", "ready", "failed"]
    text: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class ServiceContract:
    """Grant only after confirming the service identity and the operation's source semantics."""
    scope: Literal["record", "batch"]
    idempotent_prepare: bool
    status_by_key: bool


class PrepareTransport(Protocol):
    """Local interface, not a claim about the remote HTTP form or complaint status protocol."""
    def contract(self, operation: Operation) -> ServiceContract | None: ...
    def lookup(self, identity: Identity) -> Binding | None: ...
    def prepare(self, binding: Binding, idempotency_key: str, *, request_id: str | None = None) -> Result: ...
    def status(self, binding: Binding, idempotency_key: str, *, request_id: str | None = None) -> Result: ...


def get_prepare_transport(db: DbSession) -> PrepareTransport | None:
    if manual_drafts():
        from .draft_transport import ManualDrafts
        return ManualDrafts(db)
    return None


Transport = Annotated[PrepareTransport | None, Depends(get_prepare_transport)]


def _available(transport, operation):
    # A cabinet/batch generation or an HTML-only source without scoped status is insufficient.
    return transport is not None and transport.contract(operation) == ServiceContract("record", True, True)


class PultDraftJob(Base):
    __tablename__ = "pult_draft_jobs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    key: Mapped[str] = mapped_column(String(64), unique=True)
    account_id: Mapped[str] = mapped_column(String(40), index=True)
    operation: Mapped[str] = mapped_column(String(12))
    local_record_id: Mapped[str] = mapped_column(String(180))
    wb_id: Mapped[str] = mapped_column(String(180))
    rec_id: Mapped[int]
    revision: Mapped[str] = mapped_column(String(180))
    status: Mapped[str] = mapped_column(String(12))
    text: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[int]
    created_at = mapped_column(DateTime(timezone=True), default=utcnow)


class PultDraftReceipt(Base):
    __tablename__ = "pult_draft_receipts"
    request_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    actor_id: Mapped[int]
    job_id: Mapped[str] = mapped_column(ForeignKey("pult_draft_jobs.id"))


class Prepare(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=40)
    operation: Operation
    local_record_id: str = Field(min_length=1, max_length=180)
    request_id: UUID
    confirm_paid: StrictBool
    restore_epoch: UUID | None = None
    preparation_key: str = Field(pattern=r"^[a-f0-9]{64}$")


def _require_operation(request, operation):
    principal = require_pult_access(request, "ai.prepare")
    section = {"review": "reviews", "complaint": "reviews", "question": "questions", "chat": "chats"}[operation]
    if not principal.can(section):
        raise HTTPException(403, "Нет права на этот раздел CRM.")
    return principal


def _identity(db, account_id, operation, local_id):
    if account_id == "all":
        raise HTTPException(422, "Выберите один кабинет.")
    if operation == "chat":
        _account_scope(db, account_id)
        if not local_id.isascii() or not local_id.isdecimal() or len(local_id) > 18 or local_id.startswith("0"):
            raise HTTPException(404, "Чат не найден.")
        wb_id = db.scalar(select(Chat.wb_chat_id).where(Chat.id == int(local_id), Chat.account_id == account_id))
        if not wb_id:
            raise HTTPException(404, "Чат не найден в выбранном кабинете.")
        return Identity(account_id, operation, wb_id)
    _verified_reply_source(db, account_id, "question" if operation == "question" else "review", local_id)
    return Identity(account_id, operation, local_id)


def _lookup(transport, identity):
    if not _available(transport, identity.operation):
        return None, DISCONNECTED, "disconnected"
    from .draft_transport import Ineligible
    try:
        binding = transport.lookup(identity)
    except Ineligible as exc:
        return None, str(exc), exc.code
    except PermissionError:
        return None, "Пульт отклонил доступ к записи.", "out_of_scope"
    except OSError:
        return None, "Не удалось проверить запись в пульте.", "unavailable"
    if (not isinstance(binding, Binding) or binding.identity != identity or type(binding.rec_id) is not int
            or not 0 < binding.rec_id < 2**63 or not isinstance(binding.revision, str)
            or not binding.revision.strip() or len(binding.revision) > 180):
        return None, UNCONFIRMED, "unconfirmed"
    return binding, None, None


def _settings_enabled(db, identity):
    _, accounts, _ = _configuration(db, manual=manual_drafts())
    return any(a["id"] == identity.account_id and a["effective_by_settings"][AGENTS[identity.operation][1]]
               for a in accounts)


def _saved_suggestion(db, identity):
    if identity.operation != "review":
        return None
    saved = db.get(ImportedReviewSuggestion, (identity.account_id, identity.wb_id))
    if not saved or saved.state != "ready" or not saved.text:
        return None
    row = db.scalar(select(ReviewSnapshot).where(ReviewSnapshot.account_id == identity.account_id,
                                                 ReviewSnapshot.feedback_id == identity.wb_id))
    if row and saved.review_digest == current_review_digest(db, row):
        return {"text": saved.text, "suggestion_id": saved.suggestion_id}
    return None


def _view(job):
    agent = AGENTS[job.operation][0]
    if job.operation == "review" and not job.revision.startswith(SOL_PREFIX):
        agent = "Луна"
    return {"id": job.id, "account_id": job.account_id, "operation": job.operation,
            "local_record_id": job.local_record_id, "agent": agent,
            "status": job.status, "text": job.text, "reason": job.reason}


def _record_jobs(identity, local_id):
    return select(PultDraftJob).where(
        PultDraftJob.account_id == identity.account_id, PultDraftJob.operation == identity.operation,
        PultDraftJob.local_record_id == local_id, PultDraftJob.wb_id == identity.wb_id)


def _review_job(db, identity, local_id, transport):
    """Keep legacy and Sol work on its original request, even when lookup has no key."""
    if identity.operation != "review":
        return None
    statement = _record_jobs(identity, local_id).order_by(PultDraftJob.created_at.desc())
    pending = db.scalar(statement.where(PultDraftJob.status.in_(("unknown", "pending"))).limit(1))
    if pending:
        return pending
    if hasattr(transport, "current"):
        for ready in db.scalars(statement.where(PultDraftJob.status == "ready")):
            if transport.current(Binding(identity, ready.rec_id, ready.revision)):
                return ready
    return None


def _job_available(transport, binding):
    if hasattr(transport, "job_available"):
        return transport.job_available(binding)
    return _available(transport, binding.identity.operation)


@router.get("/context")
def context(account_id: str, operation: Operation, local_record_id: str, request: Request,
            db: DbSession, transport: Transport):
    principal = _require_operation(request, operation)
    identity = _identity(db, account_id, operation, local_record_id)
    enabled = _settings_enabled(db, identity)
    job = _review_job(db, identity, local_record_id, transport)
    connected = _available(transport, operation)
    binding = reason = code = None
    if not enabled:
        reason = "Агент выключен в настройках CRM или кабинета."
    elif job and job.revision.startswith(("crm-v1:", SOL_PREFIX)):
        connected = _job_available(transport, Binding(identity, job.rec_id, job.revision))
        if not connected and job.status != "ready":
            reason = DISCONNECTED
    else:
        binding, reason, code = _lookup(transport, identity)
        statement = _record_jobs(identity, local_record_id)
        job = db.scalar(statement.where(PultDraftJob.status.in_(("unknown", "pending"))).limit(1))
        if job is None and binding:
            job = db.scalar(statement.where(PultDraftJob.key == binding.key()).limit(1))
    if job and operation == "review" and (job.created_by != principal.id or not enabled):
        code = "existing_draft" if enabled else "disabled"
        reason = reason or "Для этого отзыва есть задание другого сотрудника."
        job = None
    if not reason and binding:
        try:
            check_external_send(db, account_id, "pult_ai", identity.wb_id, binding.key(), preparing=True)
        except HTTPException as error:
            reason = error.detail
    view = _validated(_view(job), identity, db, transport) if job else None
    return {"account_id": account_id, "operation": operation, "local_record_id": local_record_id,
            "agent": view["agent"] if view else AGENTS[operation][0], "connected": connected,
            "source_confirmed": binding is not None, "can_prepare": reason is None and binding is not None and job is None,
            "existing_job": code in ("existing_draft", "previous_job", "busy"),
            "unconfirmed_job": code == "generation_unconfirmed",
            "lookup_failed": code in ("unavailable", "unconfirmed", "disconnected",
                                      "generator_unavailable", "relay_unavailable"),
            "reason": reason, "paid": True, "price": None, "restore_epoch": current_restore_epoch(db),
            "preparation_key": binding.key() if binding else None,
            "job": view, "imported_suggestion": _saved_suggestion(db, identity) if enabled else None}


def _refresh(db, job, binding, transport, *, prepare):
    # No write transaction around a service call. Terminal results win over late poll responses.
    method = transport.prepare if prepare else transport.status
    key, job_id = job.key, job.id
    db.commit()
    text, reason = None, None
    try:
        result = method(binding, key, request_id=job_id) if binding.sol else method(binding, key)
        if (not isinstance(result, Result) or result.binding != binding or result.idempotency_key != key
                or result.status not in {"pending", "ready", "failed"}
                or (result.status == "ready" and (not isinstance(result.text, str) or not result.text.strip()))):
            status, reason = "unknown", UNKNOWN
        else:
            status = result.status
            if status == "ready":
                text = result.text
            elif status == "failed":
                reason = result.reason or "Пульт сообщил об ошибке подготовки."
    except PermissionError:
        # A refused status read does not prove that the original paid call failed.
        status = "unknown" if not prepare else "failed"
        reason = "Пульт отклонил доступ."
    except UnconfirmedDraft as exc:
        status, reason = "unknown", str(exc)
    except OSError:
        status, reason = "unknown", UNKNOWN
    db.execute(update(PultDraftJob).where(PultDraftJob.id == job_id,
               PultDraftJob.status.in_(("pending", "unknown"))).values(status=status, text=text, reason=reason))
    db.commit()
    return _view(db.get(PultDraftJob, job_id, populate_existing=True))


def _validated(view, identity, db, transport):
    if view and view["status"] == "ready":
        job = db.get(PultDraftJob, view["id"])
        if job.revision.startswith(("crm-v1:", SOL_PREFIX)) and (
                not hasattr(transport, "current")
                or not transport.current(Binding(identity, job.rec_id, job.revision))):
            return {**view, "status": "failed", "text": None,
                    "reason": "Запись изменилась. Откройте актуальную карточку."}
    return view


def _replay(db, body, identity, actor_id):
    receipt = db.get(PultDraftReceipt, str(body.request_id))
    if receipt:
        job = db.get(PultDraftJob, receipt.job_id)
        if job.operation == "review" and job.created_by != actor_id:
            raise HTTPException(403, "Нет доступа к этому черновику.")
        if (receipt.actor_id, job.account_id, job.operation, job.local_record_id, job.wb_id, job.key) != (
                actor_id, body.account_id, body.operation, body.local_record_id, identity.wb_id, body.preparation_key):
            raise HTTPException(409, "Номер попытки уже использован для другого запроса.")
        return _view(job)


@router.post("/prepare")
def prepare(body: Prepare, request: Request, db: DbSession, transport: Transport):
    principal = _require_operation(request, body.operation)
    require_own_page(request)
    if not body.confirm_paid:
        raise HTTPException(422, "Подтвердите платную подготовку черновика.")
    identity = _identity(db, body.account_id, body.operation, body.local_record_id)
    if identity.operation == "review" and not _settings_enabled(db, identity):
        raise HTTPException(409, "Агент выключен в настройках CRM или кабинета.")
    previous = _replay(db, body, identity, principal.id)
    if previous:
        return _validated(previous, identity, db, transport)
    existing = _review_job(db, identity, body.local_record_id, transport)
    if existing and existing.revision.startswith(("crm-v1:", SOL_PREFIX)):
        if existing.created_by != principal.id or existing.key != body.preparation_key:
            raise HTTPException(409, "У отзыва уже есть задание.")
        return _validated(_view(existing), identity, db, transport)
    db.commit()  # release any DB snapshot during the read-only source lookup
    binding, reason, _ = _lookup(transport, identity)
    if reason:
        raise HTTPException(503 if reason == DISCONNECTED else 409, reason)
    key = binding.key()
    if key != body.preparation_key:
        raise HTTPException(409, "Запись пульта изменилась. Откройте карточку заново.")
    _require_operation(request, body.operation)
    db.commit()  # lookup projected the CRM record. Drop its read snapshot before locking.
    _writer(request, db)
    if hasattr(transport, "current") and not transport.current(binding):
        raise HTTPException(409, "Обращение изменилось. Откройте карточку заново.")
    if _identity(db, body.account_id, body.operation, body.local_record_id) != identity:
        raise HTTPException(409, UNCONFIRMED)
    previous = _replay(db, body, identity, principal.id)
    if previous:
        return _validated(previous, identity, db, transport)
    check_external_send(db, body.account_id, "pult_ai", identity.wb_id, key,
                        str(body.restore_epoch) if body.restore_epoch else None)
    if not _settings_enabled(db, identity):
        raise HTTPException(409, "Агент выключен в настройках CRM или кабинета.")
    job = db.scalar(select(PultDraftJob).where(PultDraftJob.key == key))
    if job and identity.operation == "review" and job.created_by != principal.id:
        raise HTTPException(409, "У отзыва уже есть задание другого сотрудника.")
    if not job and binding.sol and _review_job(db, identity, body.local_record_id, transport):
        raise HTTPException(409, "У отзыва уже есть задание.")
    if not job and db.scalar(_record_jobs(identity, body.local_record_id)
                             .where(PultDraftJob.status.in_(("unknown", "pending"))).limit(1)):
        raise HTTPException(409, "Сначала проверьте статус предыдущего задания по этой записи.")
    created = job is None
    if created:
        # For Sol, the local primary key permanently records the first request UUID.
        job_id = str(body.request_id if binding.sol else uuid4())
        if db.get(PultDraftJob, job_id):
            raise HTTPException(409, "Номер попытки уже использован для другого запроса.")
        job = PultDraftJob(id=job_id, key=key, account_id=body.account_id, operation=body.operation,
                local_record_id=body.local_record_id, wb_id=identity.wb_id, rec_id=binding.rec_id,
                revision=binding.revision, status="pending", created_by=principal.id)
        db.add(job)
        db.flush()
    db.add(PultDraftReceipt(request_id=str(body.request_id), actor_id=principal.id, job_id=job.id))
    db.commit()  # a restart or timeout must never cause another paid dispatch
    if created:
        return _validated(_refresh(db, job, binding, transport, prepare=True), identity, db, transport)
    return _validated(_view(job), identity, db, transport)


@router.get("/jobs/{job_id}")
def status(job_id: UUID, account_id: str, request: Request, db: DbSession, transport: Transport):
    require_pult_access(request, "ai.prepare")
    job = db.get(PultDraftJob, str(job_id))
    if not job or job.account_id != account_id:
        raise HTTPException(404, "Задание не найдено в выбранном кабинете.")
    principal = _require_operation(request, job.operation)
    if job.operation == "review" and job.created_by != principal.id:
        raise HTTPException(404, "Задание не найдено в выбранном кабинете.")
    identity = _identity(db, account_id, job.operation, job.local_record_id)
    if job.operation == "review" and not _settings_enabled(db, identity):
        raise HTTPException(403, "Агент выключен в настройках CRM или кабинета.")
    if identity.wb_id != job.wb_id:
        raise HTTPException(404, UNCONFIRMED)
    if job.status in ("ready", "failed"):
        return _validated(_view(job), identity, db, transport)
    binding = Binding(identity, job.rec_id, job.revision)
    if not _job_available(transport, binding):
        return {**_view(job), "reason": DISCONNECTED}
    view = _refresh(db, job, binding, transport, prepare=False)
    return _validated(view, identity, db, transport)
