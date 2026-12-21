"""CRM workspaces with local drafts and explicitly confirmed one-shot WB replies."""

from __future__ import annotations

import json
import hashlib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select, tuple_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session
from .wb_rate_limits import WBQuotaWait
from . import product_report_access

from . import STATIC_REVISION, analytics_overview, question_catalog, return_workspace, review_catalog
from .config import get_settings
from .request_guard import require_own_page
from .access_control import READ_ONLY, owner_user_id, source_visible, visible_read_counts
from .user_auth import owner_admin
from .response_cache import cached_endpoint
from .account_registry import analytics_account_ids, enabled_account_filter, is_enabled_account, narrow_all, paired_supplier_id
from .database import SessionLocal
from .restore_protection import check_external_send, current_restore_epoch
from .models import (
    Account,
    Chat,
    InternalWbObservation,
    ItemRatingSnapshot,
    OfficialOrderFeedSnapshot,
    OrderFeedSnapshot,
    OrderSnapshot,
    ProductSnapshot,
    ReturnHistorySnapshot,
    ReturnDeadlineChange,
    ReturnSnapshot,
    ReviewSnapshot,
    NegativeReviewClassification,
    ReplyDraft,
    ReplyActionLog,
    utcnow,
    SellerFeedbackSnapshot,
    SyncState,
)
from .question_repository import QuestionSnapshot, merge_question_fields, question_fields
from .question_answer_evidence import answer_state, answer_state_sql
from .navigation_counts import saved_chat_counts, saved_read_counts
from .feedback_paging import paging_progress
from .internal_adapters import CATALOG_CAPTURES, SELLER_REVIEWS_HOST
from .services import account_token, official_credential
from .cabinet_write_policy import allowed as cabinet_write_allowed
from .wb_case_client import WBCaseClient
from .wb_token_identity import TokenIdentityError, require_feedback_write_access
from .review_answer_evidence import EVIDENCE_KEY, LIST_FILTER_KEY, official_answer_observation, review_answer_state
from .review_f12 import ANSWER_SOURCE_KEY, F12_KEY, f12_projection, review_raw
from .review_details import review_details, review_response_display
from . import fg_analytics
from .negative_feedback import _category, _codes, current_threshold


ROOT = Path(__file__).resolve().parent
router = APIRouter()
templates = Jinja2Templates(directory=ROOT / "templates")
WORKSPACE_ACCOUNT_IDS = ("zhelezoglo", "darashina")


def get_workspace_db(request: Request):
    session = SessionLocal()
    session.info["reader_id"] = getattr(getattr(request.state, "auth_user", None), "id", None)
    try:
        yield session
    finally:
        session.close()


DbSession = Annotated[Session, Depends(get_workspace_db)]


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _account_scope(db: Session, account_id: str) -> list[str]:
    enabled = db.scalars(select(Account.id).where(
        enabled_account_filter(WORKSPACE_ACCOUNT_IDS)
    )).all()
    if account_id == "all":
        return narrow_all(enabled)
    if account_id not in enabled:
        raise HTTPException(404, "Кабинет не найден или отключён")
    return [account_id]


def _analytics_scope(db: Session, account_id: str) -> list[str]:
    return analytics_account_ids(db, account_id, WORKSPACE_ACCOUNT_IDS)


def _draft_owner(request: Request | None) -> str:
    principal = getattr(request.state, "auth_user", None) if request is not None else None
    return f"user:{principal.id}" if principal is not None else "pre_setup"


def _reply_drafts(db: Session, kind: str, rows: list[Any], owner_key: str) -> dict[tuple[str, str], ReplyDraft]:
    if not rows:
        return {}
    account_ids = {row.account_id for row in rows}
    source_ids = {row.feedback_id if kind == "review" else row.question_id for row in rows}
    drafts = db.scalars(select(ReplyDraft).where(
        ReplyDraft.account_id.in_(account_ids), ReplyDraft.kind == kind,
        ReplyDraft.source_id.in_(source_ids), ReplyDraft.owner_key == owner_key,
    )).all()
    return {(row.account_id, row.source_id): row for row in drafts}


def _reply_actions(db: Session, kind: str, rows: list[Any]) -> dict[tuple[str, str], ReplyActionLog]:
    if not rows:
        return {}
    account_ids = {row.account_id for row in rows}
    source_ids = {row.feedback_id if kind == "review" else row.question_id for row in rows}
    actions = db.scalars(select(ReplyActionLog).where(
        ReplyActionLog.account_id.in_(account_ids), ReplyActionLog.kind == kind,
        ReplyActionLog.source_id.in_(source_ids),
    )).all()
    return {(row.account_id, row.source_id): row for row in actions}


def _verified_reply_source(db: Session, account_id: str, kind: str, source_id: str) -> None:
    if not is_enabled_account(db, account_id, WORKSPACE_ACCOUNT_IDS):
        raise HTTPException(404, "Кабинет не найден или отключён")
    if not source_id or len(source_id) > 180 or "/" in source_id:
        raise HTTPException(404, "Отзыв или вопрос не найден")
    if kind == "review":
        found = db.scalar(select(ReviewSnapshot.id).where(
            ReviewSnapshot.account_id == account_id, ReviewSnapshot.feedback_id == source_id,
        ))
    else:
        found = db.scalar(select(QuestionSnapshot.id).where(
            QuestionSnapshot.account_id == account_id, QuestionSnapshot.question_id == source_id,
        ))
    if found is None:
        raise HTTPException(404, "Отзыв или вопрос не найден в выбранном кабинете")


def _require_local_edit(request: Request) -> None:
    require_own_page(request)


def _reply_access(db: Session, account_id: str, kind: str, request: Request) -> str:
    from .cabinet_write_policy import require_allowed

    settings = get_settings()
    if settings.demo_mode or not getattr(request.state, "auth_user", None):
        raise HTTPException(403, "Ответы WB доступны только после входа в рабочую CRM")
    if not getattr(settings, "allow_review_answers" if kind == "review" else "allow_question_answers", False):
        raise HTTPException(403, "Отправка ответов в WB выключена в настройках CRM")
    require_allowed(db, settings, account_id, kind)
    if settings.wb_feedbacks_api_base_url.rstrip("/") != "https://feedbacks-api.wildberries.ru":
        raise HTTPException(403, "Для отправки ответов разрешён только официальный хост WB")
    if not is_enabled_account(db, account_id, WORKSPACE_ACCOUNT_IDS):
        raise HTTPException(404, "Кабинет не найден или отключён")
    token = account_token(settings, account_id)
    if not token:
        raise HTTPException(409, "Для кабинета не настроен WB API-токен")
    try:
        require_feedback_write_access(token, paired_supplier_id(db, account_id))
    except TokenIdentityError as exc:
        raise HTTPException(403, str(exc)) from exc
    if not product_report_access.cached_case_seller(account_id, token, settings, kind):
        raise HTTPException(409, product_report_access.case_access_reason(token))
    return token


class SendReplyBody(BaseModel):
    restore_epoch: UUID | None = None
    text: str = Field(min_length=2, max_length=5000)
    confirmation: str = Field(min_length=1, max_length=180)
    audience: Literal["public", "author"] = "public"
    acknowledge_decline: bool = Field(default=False, strict=True)


class ReplyDraftBody(BaseModel):
    text: str = Field(min_length=1, max_length=5000)
    base_revision: str | None = Field(default=None, max_length=64)


def _draft_state(draft: ReplyDraft | None, scope: tuple[str, str, str, str]) -> dict:
    text = draft.text if draft else ""
    stamp = _iso(draft.updated_at) if draft else None
    signature = [*scope, draft.id if draft else None, stamp, text]
    revision = hashlib.sha256(json.dumps(signature, ensure_ascii=False).encode()).hexdigest()
    return {"text": text, "revision": revision, "updated_at": stamp}


def _card_draft(drafts: dict, account_id: str, kind: str, source_id: str, owner: str) -> dict:
    state = _draft_state(drafts.get((account_id, source_id)), (account_id, kind, source_id, owner))
    return {f"draft_{key}": value for key, value in state.items()}


def _draft_row(db: Session, account_id: str, kind: str, source_id: str, owner: str):
    return db.scalar(select(ReplyDraft).where(
        ReplyDraft.account_id == account_id, ReplyDraft.kind == kind, ReplyDraft.source_id == source_id,
        ReplyDraft.owner_key == owner,
    ).execution_options(populate_existing=True))


@router.get("/api/workspace/drafts/{kind}/{account_id}/{source_id}")
def get_reply_draft(kind: Literal["review", "question"], account_id: str, source_id: str,
                    db: DbSession, request: Request = None):
    _verified_reply_source(db, account_id, kind, source_id)
    scope = (account_id, kind, source_id, _draft_owner(request))
    draft = _draft_row(db, *scope)
    return {"account_id": account_id, "kind": kind, "source_id": source_id,
            **_draft_state(draft, scope)}


def _write_draft(db: Session, request: Request, account_id: str, kind: str, source_id: str,
                 text: str, base_revision: str | None) -> dict:
    owner = _draft_owner(request)
    scope = (account_id, kind, source_id, owner)
    draft = _draft_row(db, *scope)

    def conflict():
        db.rollback()
        current = _draft_row(db, *scope)
        return HTTPException(409, {"code": "draft_changed", **_draft_state(current, scope)})

    if (draft is not None or base_revision is not None) and base_revision != _draft_state(draft, scope)["revision"]:
        raise conflict()
    principal = getattr(request.state, "auth_user", None)
    user_id = principal.id if principal is not None else None
    if text != (draft.text if draft else ""):
        stamp = datetime.now().astimezone().replace(tzinfo=None)
        if draft is None:
            draft = ReplyDraft(account_id=account_id, kind=kind, source_id=source_id, owner_key=owner,
                               text=text, updated_at=stamp, updated_by_user_id=user_id)
            db.add(draft)
            try:
                db.flush()
            except IntegrityError:
                db.rollback()
                if _draft_row(db, *scope) is None:
                    raise
                raise conflict() from None
        else:
            # Keep the version of an emptied draft so an old tab cannot recreate it blindly.
            stamp = max(stamp, draft.updated_at.replace(tzinfo=None) + timedelta(microseconds=1))
            changed = db.execute(update(ReplyDraft).where(
                ReplyDraft.id == draft.id, ReplyDraft.updated_at == draft.updated_at, ReplyDraft.text == draft.text,
            ).values(text=text, updated_at=stamp, updated_by_user_id=user_id)
                .execution_options(synchronize_session=False))
            if changed.rowcount != 1:
                raise conflict()
        db.refresh(draft)
    result = {"ok": True, "account_id": account_id, "kind": kind, "source_id": source_id,
              "sent_to_wb": False, **_draft_state(draft, scope)}
    db.commit()
    return result


@router.put("/api/workspace/drafts/{kind}/{account_id}/{source_id}")
def save_reply_draft(kind: Literal["review", "question"], account_id: str, source_id: str,
                     body: ReplyDraftBody, request: Request, db: DbSession):
    _require_local_edit(request)
    _verified_reply_source(db, account_id, kind, source_id)
    answer = body.text.strip()
    if not answer:
        raise HTTPException(422, "Введите текст черновика")
    return _write_draft(db, request, account_id, kind, source_id, answer, body.base_revision)


@router.delete("/api/workspace/drafts/{kind}/{account_id}/{source_id}")
def delete_reply_draft(kind: Literal["review", "question"], account_id: str, source_id: str,
                       request: Request, db: DbSession, base_revision: str | None = None):
    _require_local_edit(request)
    _verified_reply_source(db, account_id, kind, source_id)
    return _write_draft(db, request, account_id, kind, source_id, "", base_revision)


def _store_verified_review_answer(db: Session, account_id: str, source_id: str, data: dict,
                                  observed_at: datetime) -> None:
    """A repeated GET with the exact posted text confirms only the answer fields."""
    from .case_services import _datetime

    # Flush the receipt first, acquiring the SQLite writer lock. Re-read the
    # latest snapshot so a background sync cannot lose unrelated fields.
    db.flush()
    row = db.scalar(select(ReviewSnapshot).where(
        ReviewSnapshot.account_id == account_id, ReviewSnapshot.feedback_id == source_id,
    ).with_for_update().execution_options(populate_existing=True))
    if row is None:
        return
    seen = row.last_seen_at
    if seen is not None and (seen if seen.tzinfo else seen.replace(tzinfo=timezone.utc)) > observed_at:
        return
    answer = data["answer"]
    raw = review_raw(row.raw_json)
    # A GET for the answer does not refresh an older Seller Fetch observation.
    seller = f12_projection(raw, legacy_observed_at=seen)
    if seller is not None:
        raw[F12_KEY] = seller
    raw.pop(LIST_FILTER_KEY, None)
    raw.pop("isAnswered", None)
    if data.get("isAnswered") is True:
        raw["isAnswered"] = True
    raw["answer"] = {k: answer[k] for k in ("text", "status", "createdDate", "updatedDate")
                     if k in answer and type(answer[k]) in (str, float, int)}
    raw[EVIDENCE_KEY] = {"state": "answered", "source": "official", "text_confirmed": True}
    raw[ANSWER_SOURCE_KEY] = "official"
    row.raw_json = json.dumps(raw, ensure_ascii=False)
    row.seller_answer_text = answer["text"]
    row.seller_answer_status = answer["status"][:100] if isinstance(answer.get("status"), str) else None
    row.seller_answer_updated_at = _datetime(raw["answer"].get("updatedDate")) or _datetime(raw["answer"].get("createdDate"))
    row.last_seen_at = row.updated_at = observed_at


def _require_unanswered_question(db: Session, account_id: str, source_id: str) -> None:
    row = db.scalar(select(QuestionSnapshot).where(
        QuestionSnapshot.account_id == account_id, QuestionSnapshot.question_id == source_id,
    ).execution_options(populate_existing=True))
    if row is None:
        raise HTTPException(404, "Вопрос не найден в выбранном кабинете")
    state = answer_state(row)
    if state == "answered" or row.answer_created_at is not None:
        raise HTTPException(409, "На вопрос уже ответили. Редактирование из CRM выключено")
    if state != "unanswered":
        raise HTTPException(409, "Отсутствие ответа на вопрос не подтверждено. Обновите данные WB")


def _store_verified_question_answer(db: Session, account_id: str, source_id: str, data: dict,
                                    observed_at: datetime) -> None:
    """Keep the receipt and public answer together without replacing product or buyer fields."""
    db.flush()
    row = db.scalar(select(QuestionSnapshot).where(
        QuestionSnapshot.account_id == account_id, QuestionSnapshot.question_id == source_id,
    ).with_for_update().execution_options(populate_existing=True))
    if row is None:
        return
    seen = row.last_seen_at
    if seen is not None and (seen if seen.tzinfo else seen.replace(tzinfo=timezone.utc)) > observed_at:
        return
    fields = question_fields(data, is_answered=True)
    if fields:
        answer = {k: fields[k] for k in ("is_answered", "state", "answer_text", "answer_created_at")}
        merge_question_fields(row, answer, observed_at, official=True)


@router.post("/api/workspace/answers/{kind}/{account_id}/{source_id}")
async def send_official_reply(kind: Literal["review", "question"], account_id: str, source_id: str,
                              body: SendReplyBody, request: Request, db: DbSession):
    """Explicit one-shot answer. An ambiguous write blocks resending to either audience."""
    _require_local_edit(request)
    _verified_reply_source(db, account_id, kind, source_id)
    token = _reply_access(db, account_id, kind, request)
    check_external_send(db, account_id, kind, source_id,
                        restore_epoch=str(body.restore_epoch) if body.restore_epoch else None)
    text = body.text.strip()
    if not 2 <= len(text) <= 5000:
        raise HTTPException(422, "Ответ должен содержать от 2 до 5000 символов")
    if body.confirmation.strip() != source_id:
        raise HTTPException(409, "Для отправки введите точный ID отзыва или вопроса")
    if body.audience == "author":
        if kind != "question":
            raise HTTPException(422, "Ответ только автору доступен для вопросов")
        if not body.acknowledge_decline:
            raise HTTPException(422, "Подтвердите отклонение вопроса WB для отправки ответа только автору")
    if db.scalar(select(ReplyActionLog.id).where(
        ReplyActionLog.account_id == account_id, ReplyActionLog.kind == kind,
        ReplyActionLog.source_id == source_id,
    )) is not None:
        raise HTTPException(409, "Ответ по этой записи уже отправлялся из CRM. Проверьте результат в WB перед дальнейшими действиями")
    if kind == "review":
        snapshot = db.scalar(select(ReviewSnapshot).where(
            ReviewSnapshot.account_id == account_id, ReviewSnapshot.feedback_id == source_id,
        ))
        display = review_response_display(snapshot, review_raw(snapshot.raw_json))
        if display["answer_state"] == "answered":
            raise HTTPException(409, "У отзыва уже есть ответ продавца. Редактирование из CRM выключено")
        if display["answer_state"] == "rating_only":
            raise HTTPException(409, "Для оценки без отзыва ответ недоступен")
        if display["answer_state"] == "unknown" and display["previous_seller_answer"]:
            raise HTTPException(409, "Сохранён прежний ответ. Проверьте текущий статус в WB")
    else:
        _require_unanswered_question(db, account_id, source_id)

    settings = get_settings()
    async with WBCaseClient(token, settings.wb_feedbacks_api_base_url,
                            settings.wb_marketplace_api_base_url) as client:
        try:
            client.verify_case_quota(account_id, settings, kind)
            before = await (client.get_feedback(source_id) if kind == "review" else client.get_question(source_id))
        except WBQuotaWait:
            raise
        except Exception as exc:
            raise HTTPException(502, "Не удалось проверить запись в WB. Ответ не отправлен") from exc
        data = before.get("data") if isinstance(before, dict) else None
        if not isinstance(data, dict) or before.get("error") or str(data.get("id") or "") != source_id:
            raise HTTPException(409, "WB не подтвердил точный ID записи этого кабинета. Ответ не отправлен")
        if data.get("answer") not in (None, {}, "") or data.get("isAnswered") is True:
            raise HTTPException(409, "По данным WB ответ уже существует. Повторная отправка остановлена")
        if kind == "review" and official_answer_observation(data) != "unanswered":
            raise HTTPException(409, "WB не подтвердил отсутствие ответа. Отправка остановлена")
        if kind == "question" and (data.get("answer") is not None or data.get("isAnswered", False) is not False
                                   or ("answer" not in data and "isAnswered" not in data)):
            raise HTTPException(409, "WB не подтвердил отсутствие ответа на вопрос. Отправка остановлена")

        db.rollback()
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        if _reply_access(db, account_id, kind, request) != token:
            raise HTTPException(409, "Токен кабинета изменился. Ответ не отправлен")
        if kind == "question":
            _require_unanswered_question(db, account_id, source_id)
        audit = ReplyActionLog(account_id=account_id, kind=kind, source_id=source_id, audience=body.audience,
                               actor_user_id=request.state.auth_user.id,
                               text_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                               status="pending", updated_at=utcnow())
        db.add(audit)
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(409, "Ответ по этой записи уже отправляется из CRM") from exc
        audit_id = audit.id
        try:
            result = await (client.answer_feedback(source_id, text) if kind == "review"
                            else client.answer_question(source_id, text, public=body.audience == "public"))
            if result.get("error"):
                raise ValueError("WB вернул ошибку в теле ответа")
        except WBQuotaWait:
            # No HTTP attempt happened. Release the local reservation; retain the draft.
            db.delete(db.get(ReplyActionLog, audit_id))
            db.commit()
            raise
        except Exception as exc:
            audit = db.get(ReplyActionLog, audit_id)
            if audit is not None:
                audit.status = "indeterminate"
                audit.error = str(exc).replace(token, "[секрет скрыт]")[:500]
                audit.updated_at = utcnow()
                db.commit()
            raise HTTPException(502, "Результат отправки в WB неопределён. Повтор заблокирован; проверьте запись в WB") from exc

        status = "accepted_unverified"
        try:
            verified = await (client.get_feedback(source_id) if kind == "review" else client.get_question(source_id))
            observed_at = utcnow()
            verified_data = verified.get("data") if isinstance(verified, dict) else None
            answer = verified_data.get("answer") if isinstance(verified_data, dict) else None
            if (not verified.get("error") and isinstance(verified_data, dict)
                    and str(verified_data.get("id") or "") == source_id
                    and isinstance(answer, dict) and answer.get("text") == text
                    and (official_answer_observation(verified_data) == "answered" if kind == "review"
                         else verified_data.get("state") == ("wbRu" if body.audience == "public" else "none")
                         and verified_data.get("isAnswered", True) is True)):
                status = "verified"
        except Exception:
            pass  # A successful write can precede moderation/cache visibility; never send it twice.
        audit = db.get(ReplyActionLog, audit_id)
        audit.status = status
        audit.updated_at = utcnow()
        if kind == "review" and status == "verified":
            _store_verified_review_answer(db, account_id, source_id, verified_data, observed_at)
        elif kind == "question" and body.audience == "public" and status == "verified":
            _store_verified_question_answer(db, account_id, source_id, verified_data, observed_at)
        db.commit()
    return {"ok": True, "account_id": account_id, "kind": kind, "source_id": source_id,
            "status": status, "audience": body.audience, "sent_to_wb": True, "verified": status == "verified"}


def _json_object(value: str | dict[str, Any] | None) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _scalar_field(raw: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for candidate in (raw, *(raw.get(key) for key in ("claim", "request", "details", "productDetails"))):
        if not isinstance(candidate, dict):
            continue
        for key in keys:
            value = candidate.get(key)
            if isinstance(value, (str, int, float)) and str(value).strip():
                return str(value)
    return None


def _chat_links(db: Session, account_ids: list[str], rids: set[str]) -> dict[tuple[str, str], int]:
    if not account_ids or not rids:
        return {}
    orders = db.scalars(
        select(OrderSnapshot).where(
            OrderSnapshot.account_id.in_(account_ids),
            OrderSnapshot.rid.in_(rids),
            OrderSnapshot.chat_id.is_not(None),
        )
    ).all()
    chat_ids = {row.chat_id for row in orders if row.chat_id is not None}
    if not chat_ids:
        return {}
    chats = {
        row.id: row
        for row in db.scalars(select(Chat).where(Chat.id.in_(chat_ids))).all()
    }
    live = not get_settings().demo_mode
    return {
        (row.account_id, row.rid): row.chat_id
        for row in orders
        if row.chat_id in chats
        and chats[row.chat_id].account_id == row.account_id
        and not (live and chats[row.chat_id].is_demo)
    }


def _source_states(db: Session, account_ids: list[str]) -> list[dict[str, Any]]:
    if not account_ids:
        return []
    rows = db.scalars(
        select(SyncState).where(SyncState.account_id.in_(account_ids)).order_by(SyncState.account_id, SyncState.source)
    ).all()
    result = [{
        "account_id": row.account_id,
        "source": row.source,
        "status": row.status,
        "last_sync_at": _iso(row.last_sync_at),
        "last_error": row.last_error,
        **({"last_success_at": _iso(row.last_success_at), "list_progress": paging_progress(row.cursor)}
           if row.source in {"feedbacks", "questions"} else {}),
    } for row in rows]
    observed = db.execute(select(
        InternalWbObservation.account_id,
        InternalWbObservation.source_key,
        func.max(InternalWbObservation.observed_at),
        func.max(InternalWbObservation.last_observed_at),
        func.count(InternalWbObservation.id),
    ).where(
        InternalWbObservation.account_id.in_(account_ids),
        or_(
            InternalWbObservation.source_key.in_(("return_internal", "return_archive_internal", "order_feed_internal")),
            and_(InternalWbObservation.host == SELLER_REVIEWS_HOST, InternalWbObservation.method == "GET",
                 tuple_(InternalWbObservation.source_key, InternalWbObservation.path).in_(CATALOG_CAPTURES)),
        ),
    ).group_by(InternalWbObservation.account_id, InternalWbObservation.source_key)).all()
    result.extend({
        "account_id": account_id,
        "source": source,
        "status": "success",
        "last_sync_at": _iso(last_seen),
        "last_observed_at": _iso(last_observed),
        "last_error": None,
        "observations": int(count),
    } for account_id, source, last_seen, last_observed, count in observed)
    return result


@router.get("/workspace")
def workspace_page(request: Request, db: DbSession):
    principal = getattr(request.state, "auth_user", None)
    return templates.TemplateResponse(
        request=request,
        name="workspace.html",
        context={"app_version": request.app.version,
                 "local_state_scope": f"user-{principal.id}" if principal else "pre-setup",
                 "restore_epoch": current_restore_epoch(db), "static_revision": STATIC_REVISION,
                 "operations_access": bool(principal and principal.can("operations")),
                 "allowed": sorted(principal.permissions) if principal else None,
                 "owner": bool(principal and principal.is_owner),
                 "team_link": bool(principal and (principal.is_owner or owner_user_id(db) is None))},
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@router.get("/api/workspace/meta")
def workspace_meta(db: DbSession, request: Request = None):
    principal = getattr(request.state, "auth_user", None) if request is not None else None
    accounts = db.scalars(select(Account).where(
        enabled_account_filter(WORKSPACE_ACCOUNT_IDS)
    ).order_by(Account.name)).all()
    account_ids = [account.id for account in accounts]
    analytics_defaults = narrow_all(account_ids)
    settings = get_settings()
    chat_counts = saved_chat_counts(db, account_ids, include_demo=settings.demo_mode)

    def header_state(account):
        if settings.demo_mode or principal is None or not principal.can("chats"):
            return {}
        # The same two display fields as in chats. Never start a watch or fetch from WB.
        can_send = settings.allow_send_messages and cabinet_write_allowed(db, settings, account.id, "chat")
        return {"configured": bool(official_credential(db, settings, account.id).token),
                "message_mode": "enabled" if can_send else "read_only"}

    read_counts = saved_read_counts(db, account_ids, include_last_seen=True)
    reply_actions: dict[str, dict[str, bool]] = {}
    for account in accounts:
        reply_actions[account.id] = {}
        for kind in ("review", "question"):
            try:
                if request is None:
                    raise HTTPException(403)
                _reply_access(db, account.id, kind, request)
                reply_actions[account.id][kind] = True
            except HTTPException:
                reply_actions[account.id][kind] = False
    return {
        "mode": "demo" if get_settings().demo_mode else "live",
        "analytics_default_ids": analytics_defaults,
        "analytics_allowed_ids": analytics_defaults if principal and principal.can(READ_ONLY) else account_ids,
        "accounts": [{
            "id": account.id,
            "name": account.name,
            "status": account.status,
            "last_sync_at": _iso(account.last_sync_at),
            **header_state(account),
            "unread_count": chat_counts[account.id][1] if principal is None or principal.can("chats") else 0,
            "saved_read_counts": visible_read_counts(principal, read_counts[account.id]),
        } for account in accounts],
        "sources": [row for row in _source_states(db, account_ids) if source_visible(principal, row["source"])],
        "reply_actions": reply_actions,
    }


@router.get("/api/workspace/question-products")
def workspace_question_products(
    db: DbSession, account_id: str = "all", answered: bool | None = None, answer_unknown: bool = False,
    q: Annotated[str, Query(max_length=120)] = "", nm_id: str = "", article: str = "",
    date_from: date | None = None, date_to: date | None = None, page: int = 1, page_size: int = 50,
):
    accounts = _account_scope(db, account_id)
    page, page_size = max(1, page), max(1, min(200, page_size))
    conditions = question_catalog.conditions(db, accounts, answered, q, nm_id, article, date_from, date_to, answer_unknown)
    total, items = question_catalog.product_page(db, conditions, page, page_size)
    return {
        "items": items,
        **question_catalog.page_meta(db, accounts, total, len(items), page, page_size, products=True),
    }


@router.get("/api/workspace/questions")
def workspace_questions(
    db: DbSession,
    account_id: str = "all",
    answered: bool | None = None,
    answer_unknown: bool = False,
    q: Annotated[str, Query(max_length=120)] = "",
    nm_id: str = "",
    date_from: date | None = None,
    date_to: date | None = None,
    request: Request = None,
    article: str = "",
    page: int = 1,
    page_size: int = 200,
    question_id: Annotated[str | None, Query(max_length=180)] = None,
):
    account_ids = _account_scope(db, account_id)
    focused = question_id is not None
    if focused:
        question_id = question_id.strip()
        if account_id == "all" or not question_id:
            raise HTTPException(422, "Укажите кабинет и ID вопроса")
        page = page_size = 1
        visible_rows = db.scalars(select(QuestionSnapshot).where(
            QuestionSnapshot.account_id == account_id, QuestionSnapshot.question_id == question_id,
        )).all()
        total = len(visible_rows)
    else:
        page, page_size = max(1, page), max(1, min(200, page_size))
        conditions = question_catalog.conditions(db, account_ids, answered, q, nm_id, article, date_from, date_to, answer_unknown)
        total, visible_rows = question_catalog.question_page(db, conditions, page, page_size)
    owner = _draft_owner(request)
    drafts = _reply_drafts(db, "question", visible_rows, owner)
    actions = _reply_actions(db, "question", visible_rows)
    cards = review_catalog.product_cards(db, ((row.account_id, row.nm_id) for row in visible_rows))
    return {
        **question_catalog.page_meta(db, account_ids, total, len(visible_rows), page, page_size, focused=focused),
        "requested_question_id": question_id,
        "items": [{
            "account_id": row.account_id,
            "question_id": row.question_id,
            "nm_id": row.nm_id,
            **question_catalog.question_product(row, cards.get((row.account_id, row.nm_id), {})),
            "text": row.text,
            "answer_text": row.answer_text,
            "state": row.state,
            "is_answered": {"answered": True, "unanswered": False, "unknown": None}[answer_state(row)],
            "answer_state": answer_state(row),
            "was_viewed": row.was_viewed,
            "wb_indicators": row.wb_indicators.split(",") if row.wb_indicators and not row.is_answered else [],
            "wb_indicators_at": _iso(row.wb_indicators_at.replace(tzinfo=timezone.utc)) if row.wb_indicators_at and not row.is_answered else None,
            "created_at": _iso(row.question_created_at),
            "answer_created_at": _iso(row.answer_created_at),
            **_card_draft(drafts, row.account_id, "question", row.question_id, owner),
            "reply_action_status": actions[(row.account_id, row.question_id)].status if (row.account_id, row.question_id) in actions else None,
            "reply_action_audience": actions[(row.account_id, row.question_id)].audience if (row.account_id, row.question_id) in actions else None,
        } for row in visible_rows],
        "scope": "Вопросы из официального API WB или прочитанного Fetch-ответа кабинета, сохранённые в CRM. Черновики хранятся локально и не отправляются в WB.",
    }


@router.get("/api/workspace/review-products")
def workspace_review_products(
    db: DbSession, account_id: str = "all",
    rating: Annotated[int | None, Query(ge=1, le=5)] = None,
    q: Annotated[str, Query(max_length=120)] = "", nm_id: str = "",
    date_from: date | None = None, date_to: date | None = None, status: str = "",
    page: int = 1, page_size: int = 50, answer_state: str = "",
):
    account_ids = _account_scope(db, account_id)
    page, page_size = max(1, page), max(1, min(200, page_size))
    conditions = review_catalog.review_conditions(db, account_ids, rating, q, nm_id, date_from, date_to, status, answer_state)
    total, items = review_catalog.product_page(db, conditions, page, page_size)
    return {
        "items": items, "shown": len(items), "total": total, "page": page, "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size), "has_more": page * page_size < total,
        "status_options": review_catalog.status_options(db, account_ids),
    }


@router.get("/api/workspace/reviews")
def workspace_reviews(
    db: DbSession,
    account_id: str = "all",
    feedback_id: Annotated[str | None, Query(max_length=180)] = None,
    rating: Annotated[int | None, Query(ge=1, le=5)] = None,
    q: Annotated[str, Query(max_length=120)] = "",
    nm_id: str = "",
    date_from: date | None = None,
    date_to: date | None = None,
    page: int = 1,
    page_size: int = 200,
    request: Request = None,
    status: str = "",
    answer_state: str = "",
):
    page = max(1, page)
    page_size = max(1, min(200, page_size))
    account_ids = _account_scope(db, account_id)
    focused = feedback_id is not None
    if focused:
        # A report link must resolve one verified WB review inside one cabinet.
        # It ignores the saved list filters and page, which may exclude that review.
        if account_id == "all" or not feedback_id.strip():
            raise HTTPException(422, "Укажите кабинет и ID отзыва")
        page, page_size = 1, 1
        page_rows = db.scalars(select(ReviewSnapshot).where(
            ReviewSnapshot.account_id == account_id,
            ReviewSnapshot.feedback_id == feedback_id.strip(),
        )).all()
        total = len(page_rows)
    else:
        conditions = review_catalog.review_conditions(db, account_ids, rating, q, nm_id, date_from, date_to, status, answer_state)
        total, page_rows = review_catalog.review_page(db, conditions, page, page_size)
    owner = _draft_owner(request)
    drafts = _reply_drafts(db, "review", page_rows, owner)
    actions = _reply_actions(db, "review", page_rows)
    details = review_details(db, page_rows)
    links = _chat_links(db, account_ids, {item["rid"] for item in details.values() if item["rid"]})
    cards = review_catalog.product_cards(db, {(row.account_id, row.nm_id) for row in page_rows if row.nm_id})
    classifications = {(row.account_id, row.feedback_id): row for row in db.scalars(
        select(NegativeReviewClassification).where(
            NegativeReviewClassification.account_id.in_(account_ids),
            NegativeReviewClassification.feedback_id.in_([row.feedback_id for row in page_rows]),
        )
    )} if page_rows else {}
    current_thresholds = {key: current_threshold(db, key) for key in {row.account_id for row in page_rows}}
    items = []
    for row in page_rows:
        raw = _json_object(row.raw_json)
        detail = details[row.id]
        card = cards.get((row.account_id, row.nm_id), {})
        product_view = review_catalog.product_fields(raw, card)
        f12 = f12_projection(raw, legacy_observed_at=row.last_seen_at)
        product = _json_object(f12.get("productInfo")) if f12 else {}
        classification = classifications.get((row.account_id, row.feedback_id))
        source_category = _category(product.get("category"))
        threshold = current_thresholds[row.account_id]
        items.append({
        **detail,
        "account_id": row.account_id,
        "feedback_id": row.feedback_id,
        "nm_id": row.nm_id,
        "status": row.status if row.status_explicit and row.status else "Статус не определён",
        "status_source": row.status_source if row.status_explicit else None,
        "created_at": _iso(row.review_created_at),
        "updated_at": _iso(row.updated_at),
        "first_saved_text": row.original_text,
        "product_name": product_view["product_name"],
        "supplier_article": product_view["supplier_article"],
        "product_source": product_view["product_source"],
        "product_photo_url": product_view["photo_url"],
        "product_cover": review_catalog.product_cover_path(row, card, "review"),
        "f12_source": f12.get("source") if f12 else None,
        "f12_observed_at": f12.get("observed_at") if f12 else None,
        "f12_valuation": f12.get("valuation") if f12 else None,
        "f12_rid": f12.get("rid") if f12 else None,
        "reason_codes": _codes(classification),
        "primary_reason_code": classification.primary_reason_code if classification else None,
        "category_key": classification.category_key if classification and classification.category_key else source_category,
        "category_source": "manual_reason" if classification and classification.category_key and classification.category_key != source_category
                           else "seller_internal_fetch" if source_category else None,
        "current_negative_threshold": threshold,
        "current_rating_is_negative": bool(row.rating is not None and row.rating <= threshold),
        "chat_id": links.get((row.account_id, detail["rid"])),
        **_card_draft(drafts, row.account_id, "review", row.feedback_id, owner),
        "reply_action_status": actions[(row.account_id, row.feedback_id)].status if (row.account_id, row.feedback_id) in actions else None,
        })
    return {
        "items": items,
        "shown": len(items),
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size),
        "has_more": page * page_size < total,
        "requested_feedback_id": feedback_id.strip() if focused else None,
        "status_options": review_catalog.status_options(db, account_ids),
        "scope": "Сохранённые в CRM отзывы; полнота зависит от синхронизации и прав токена WB. Черновики хранятся локально и не отправляются в WB.",
    }


class ReturnDeadlineUpdate(BaseModel):
    minutes: Annotated[int, Field(strict=True, gt=0, le=2_147_483_647)] | None
    revision: int = Field(strict=True, ge=0)


@router.get("/api/workspace/return-deadline-settings")
def return_deadline_settings(request: Request, db: DbSession):
    actor = getattr(request.state, "auth_user", None) if request else None
    return {**return_workspace.deadline_warning(db), "editable": owner_admin(actor)}


@router.put("/api/workspace/return-deadline-settings")
def update_return_deadline_settings(body: ReturnDeadlineUpdate, request: Request, db: DbSession):
    _require_local_edit(request)
    actor = getattr(request.state, "auth_user", None)
    if not owner_admin(actor):
        raise HTTPException(403, "Порог предупреждения может изменить только владелец CRM")
    current = return_workspace.deadline_warning(db)
    if current["minutes"] == body.minutes:
        return {**current, "editable": True}
    if current["revision"] == body.revision:
        result = db.execute(sqlite_insert(ReturnDeadlineChange).values(
            id=body.revision + 1, minutes=body.minutes, actor_user_id=actor.id).on_conflict_do_nothing())
        if result.rowcount:
            db.commit()
            return {"minutes": body.minutes, "revision": body.revision + 1, "editable": True}
    db.rollback()
    raise HTTPException(409, "Порог уже изменён. Проверьте текущее значение.")


@router.get("/api/workspace/returns")
def workspace_returns(
    db: DbSession, account_id: str = "all", q: Annotated[str, Query(max_length=180)] = "",
    page: int = 1, page_size: int = 200, history_page: int = 1, history_page_size: int = 200,
    request_number: Annotated[str | None, Query(max_length=180)] = None,
    request: Request = None,
):
    accounts = _account_scope(db, account_id)
    page, page_size = max(1, page), max(1, min(200, page_size))
    history_page, history_page_size = max(1, history_page), max(1, min(200, history_page_size))
    if request_number is not None:
        request_number = request_number.strip()
        if account_id == "all" or not request_number:
            raise HTTPException(422, "Укажите кабинет и номер заявки")
        page = page_size = 1
    result = return_workspace.journal(db, accounts, q, page, page_size, history_page, history_page_size, request_number)
    result["deadline_warning"] = return_deadline_settings(request, db)
    return result


def _confirmed_seller_orders(db: Session, page_keys: set[tuple[str, str]]) -> dict[tuple[str, str], OrderFeedSnapshot]:
    """Corroborate records across the two WB feeds using immutable evidence."""
    if not page_keys:
        return {}
    seller, official = OrderFeedSnapshot, OfficialOrderFeedSnapshot
    records = db.scalars(select(seller).join(official, and_(
        official.account_id == seller.account_id, official.srid == seller.feed_order_id,
        official.nm_id == seller.product_id_raw, official.created_at_wb == seller.created_raw,
    )).where(tuple_(seller.account_id, seller.feed_order_id).in_(page_keys)))
    confirmed = {}
    for row in records:
        if not (row.feed_order_id.strip() and row.product_id_raw and row.product_id_raw.isascii()
                and row.product_id_raw.isdecimal() and int(row.product_id_raw) > 0):
            continue
        try:
            created = datetime.fromisoformat(row.created_raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if created.tzinfo is not None:
            confirmed[(row.account_id, row.feed_order_id)] = row
    return confirmed


def _seller_product_in_order(row: OrderFeedSnapshot) -> dict:
    return {"product_name": row.product_name, "vendor_code": row.vendor_code, "subject_name": row.subject_name}


@router.get("/api/workspace/orders")
def workspace_orders(
    db: DbSession,
    account_id: str = Query(default="all"),
    q: str = Query(default="", max_length=120),
    page: int = 1,
    page_size: int = 50,
    srid: str | None = None,
):
    if page < 1 or page_size < 1 or page_size > 100:
        raise HTTPException(status_code=422, detail="Invalid page")
    account_ids = _account_scope(db, account_id)
    query = q.strip()
    feed_where = [OrderFeedSnapshot.account_id.in_(account_ids)]
    official_where = [OfficialOrderFeedSnapshot.account_id.in_(account_ids)]
    if srid is not None:
        # Deep links select exactly one official record and its corroborating evidence.
        official_where.append(OfficialOrderFeedSnapshot.srid == srid)
        feed_where.append(False)
    elif query:
        pattern = f"%{query}%"
        feed_where.append(or_(*(column.ilike(pattern) for column in (
            OrderFeedSnapshot.feed_order_id, OrderFeedSnapshot.product_id_raw, OrderFeedSnapshot.product_name,
            OrderFeedSnapshot.vendor_code, OrderFeedSnapshot.brand_name,
            OrderFeedSnapshot.warehouse_title,
        ))))
        official_where.append(or_(*(column.ilike(pattern) for column in (
            OfficialOrderFeedSnapshot.srid, OfficialOrderFeedSnapshot.nm_id,
            OfficialOrderFeedSnapshot.status, OfficialOrderFeedSnapshot.warehouse_name,
        ))))
    feed_total = db.scalar(select(func.count(OrderFeedSnapshot.id)).where(*feed_where)) or 0
    official_total = db.scalar(select(func.count(OfficialOrderFeedSnapshot.id)).where(*official_where)) or 0
    offset = (page - 1) * page_size
    selected = db.scalars(select(OrderFeedSnapshot).where(*feed_where).order_by(
        OrderFeedSnapshot.observed_at.desc(), OrderFeedSnapshot.id.desc(),
    ).offset(offset).limit(page_size)).all() if account_ids else []
    official_selected = db.scalars(select(OfficialOrderFeedSnapshot).where(*official_where).order_by(
        OfficialOrderFeedSnapshot.observed_at.desc(), OfficialOrderFeedSnapshot.id.desc(),
    ).offset(offset).limit(page_size)).all() if account_ids else []
    keys = {(row.account_id, row.feed_order_id) for row in selected} | {(row.account_id, row.srid) for row in official_selected}
    confirmed = _confirmed_seller_orders(db, keys)
    feed_periods = []
    seen_period_accounts: set[str] = set()
    for observation in db.scalars(select(InternalWbObservation).where(
        InternalWbObservation.account_id.in_(account_ids),
        InternalWbObservation.source_key == "order_feed_internal",
    ).order_by(InternalWbObservation.observed_at.desc())).all() if account_ids else []:
        if observation.account_id in seen_period_accounts:
            continue
        request = _json_object(observation.request_json)
        if request.get("period_start") and request.get("period_end"):
            projection = _json_object(_json_object(observation.response_json).get("order_feed_projection"))
            feed_periods.append({
                "account_id": observation.account_id,
                "start": request["period_start"],
                "end": request["period_end"],
                "has_more_in_response": projection.get("has_more") is True,
                "observed_at": _iso(observation.observed_at),
            })
            seen_period_accounts.add(observation.account_id)
    return {
        "captured_periods": feed_periods,
        "official_items": [{
            "account_id": row.account_id, "srid": row.srid, "nm_id": row.nm_id,
            "status": row.status, "cancel_type": row.cancel_type,
            "created_at": row.created_at_wb, "updated_at": row.updated_at_wb,
            "seller_price": row.seller_price, "currency": row.currency,
            "warehouse_name": row.warehouse_name,
            "is_mp": row.is_mp, "is_b2b": row.is_b2b, "observed_at": _iso(row.observed_at),
            "seller_evidence": _seller_product_in_order(confirmed[(row.account_id, row.srid)])
            if (row.account_id, row.srid) in confirmed else None,
        } for row in official_selected],
        "items": [{
            "account_id": row.account_id,
            "feed_order_id": row.feed_order_id,
            "status_raw": row.status_raw,
            "created_raw": row.created_raw,
            "updated_raw": row.updated_raw,
            "product_id_raw": row.product_id_raw,
            "is_b2b": row.is_b2b,
            "official_srid": row.feed_order_id if (row.account_id, row.feed_order_id) in confirmed else None,
            **_seller_product_in_order(row),
            "product_photo_url": row.product_photo_url,
            "feedback_rating_raw": row.feedback_rating_raw,
            "product_rating_raw": row.product_rating_raw,
            "brand_name": row.brand_name,
            "warehouse_title": row.warehouse_title,
            "observed_at": _iso(row.observed_at),
        } for row in selected],
        "page": page,
        "page_size": page_size,
        "feed_total": feed_total,
        "official_total": official_total,
        "pages": max(1, (max(feed_total, official_total) + page_size - 1) // page_size),
        "has_more": page * page_size < max(feed_total, official_total),
        "scope": "Официальная лента WB и сохранённая лента кабинета. Записи связаны при совпадении кабинета, ID заказа, артикула WB и времени создания.",
    }


@router.get("/api/workspace/analytics/products/feedbacks")
def workspace_seller_feedback_records(
    db: DbSession, account_id: str, nm_id: str,
    sample: Literal["F", "G"], date_from: date | None = None, date_to: date | None = None,
    page: Annotated[int, Query(ge=1)] = 1, page_size: Annotated[int, Query(ge=1, le=100)] = 25,
):
    if account_id == "all" or "," in account_id:
        raise HTTPException(422, "Для детализации отзывов выберите один кабинет")
    if not fg_analytics.valid_article(nm_id):
        raise HTTPException(422, "Укажите точный артикул WB")
    _analytics_scope(db, account_id)
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, "Дата начала позже даты окончания")
    window = analytics_overview.Window(date_from, date_to)
    rows = fg_analytics.seller_sample_rows(db, [account_id], window, article=nm_id)
    return review_catalog.seller_feedback_page(rows, account_id, nm_id, window, sample, page, page_size)


@router.get("/api/workspace/seller-feedback-trend")
def workspace_seller_feedback_trend(
    db: DbSession,
    nm_id: str,
    account_id: str = "all",
    date_from: date | None = None,
    date_to: date | None = None,
    limit: int = 365,
):
    if not fg_analytics.valid_article(nm_id) or not 1 <= limit <= 366:
        raise HTTPException(422, "Некорректный артикул WB или размер истории")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, "Дата начала позже даты окончания")
    return fg_analytics.daily_history(db, _analytics_scope(db, account_id), analytics_overview.Window(date_from, date_to), nm_id, limit)


@router.get("/api/analytics/products/fg")
def workspace_fg_products(
    db: DbSession, window: analytics_overview.SelectedWindow, account_id: str = "all", category: str = "", article: str = "",
    category_unknown: bool = False, article_unknown: bool = False, q: str = "", page: int = Query(1, ge=1),
    page_size: int = Query(30, ge=1, le=200),
):
    return fg_analytics.product_page(db, _analytics_scope(db, account_id), window, category=category,
                                    category_unknown=category_unknown, article=article, article_unknown=article_unknown,
                                    q=q, page=page, page_size=page_size)


@router.get("/api/workspace/analytics/overview")
@cached_endpoint("workspace_overview", stale=True, seed_ids=WORKSPACE_ACCOUNT_IDS)
def cabinet_overview(db: DbSession, window: analytics_overview.SelectedWindow, account_id: str = "all"):
    return analytics_overview.overview(db, _analytics_scope(db, account_id), window)


@router.get("/api/workspace/analytics/overview/records")
def cabinet_overview_records(db: DbSession, window: analytics_overview.SelectedWindow, metric: str,
                             account_id: str = "all", page: int = Query(1, ge=1),
                             page_size: int = Query(20, ge=1, le=100)):
    return analytics_overview.overview_records(db, _analytics_scope(db, account_id), window, metric, page, page_size)


@router.get("/api/workspace/analytics/ratings")
def workspace_ratings(db: DbSession, account_id: str = "all",
                      q: Annotated[str, Query(max_length=120)] = "",
                      offset: Annotated[int, Query(ge=0)] = 0,
                      limit: Annotated[int, Query(ge=1, le=100)] = 25):
    """Read only the latest saved official ratings; never trigger a WB refresh."""
    ids = sorted(_analytics_scope(db, account_id))
    rating = ItemRatingSnapshot
    filters = [rating.account_id.in_(ids)]
    needle = q.strip().casefold()
    if needle:
        review_catalog._register_search(db)
        filters.append(func.instr(func.crm_folded(rating.nm_id, rating.title), needle) > 0)
    total = db.scalar(select(func.count()).select_from(rating).where(*filters))
    rows = db.scalars(select(rating).where(*filters).order_by(
        rating.feedback_count.desc(), rating.account_id, rating.nm_id
    ).offset(offset).limit(limit)).all()
    counts = dict(db.execute(select(rating.account_id, func.count()).where(
        rating.account_id.in_(ids)).group_by(rating.account_id)).all())
    states = {s.account_id: s for s in db.scalars(select(SyncState).where(
        SyncState.account_id.in_(ids), SyncState.source == "item_rating_api"))}

    def stamp(value):
        if value is None:
            return None
        return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None
                else value.astimezone(timezone.utc)).isoformat()

    sources = []
    for cabinet in ids:
        state = states.get(cabinet)
        sources.append({"account_id": cabinet, "status": state.status if state else "pending",
                        "last_attempt_at": stamp(state.last_sync_at) if state else None,
                        "last_success_at": stamp(state.last_success_at) if state else None,
                        "count": counts.get(cabinet, 0)})
    return {"offset": offset, "limit": limit, "total": total, "sources": sources, "items": [
        {"account_id": row.account_id, "nm_id": row.nm_id, "title": row.title,
         "feedback_rating": row.feedback_rating, "feedback_count": row.feedback_count,
         "disqualified": row.disqualified, "is_shadowed": row.is_shadowed,
         "period_start": row.period_start, "period_end": row.period_end,
         "observed_at": stamp(row.observed_at),
         "stars": [row.one_star, row.two_star, row.three_star, row.four_star, row.five_star]}
        for row in rows]}


@router.get("/api/workspace/analytics")
def workspace_analytics_response(request: Request, db: DbSession, account_id: str = Query(default="all")):
    # Negative feedback also reads complaint counts here. Keep diagnostics owner-only
    # without mutating the cached shared result when the same cabinets are selected.
    data = workspace_analytics(db=db, account_id=account_id)
    if db.info.get("reader_id") and data.get("counts"):
        ids = _analytics_scope(db, account_id)
        totals = saved_chat_counts(db, ids, include_demo=get_settings().demo_mode)
        data = {**data, "counts": {**data["counts"], "unread_messages": sum(row[1] for row in totals.values())}}
    principal = getattr(request.state, "auth_user", None)
    if principal and principal.is_owner:
        return data
    return {**data, "sources": []}


@cached_endpoint("workspace_analytics", stale=True, seed_ids=WORKSPACE_ACCOUNT_IDS)
def workspace_analytics(db: DbSession, account_id: str = Query(default="all")):
    account_ids = _analytics_scope(db, account_id)
    if not account_ids:
        return {"counts": {}, "ratings": [], "sources": [], "scope": "Нет включённых кабинетов."}
    live = not get_settings().demo_mode
    chat_filter = [Chat.account_id.in_(account_ids)]
    if live:
        chat_filter.append(Chat.is_demo.is_(False))
    chat_count = db.scalar(select(func.count(Chat.id)).where(*chat_filter)) or 0
    unread_count = db.scalar(select(func.coalesce(func.sum(Chat.unread), 0)).where(*chat_filter)) or 0
    from .review_units import review_units
    review_count = supplement_count = 0
    answer_count = unknown_count = rating_only_count = 0
    explicit_statuses: dict[str, int] = {}
    ratings: dict[int, int] = {}
    complaint_statuses: dict[str, int] = {}
    for original, review, supplement in review_units(db, account_ids, lightweight=True):
        review_count += 1
        supplement_count += int(supplement is not None)
        if review.status_explicit:
            code = str(review.status_code)
            explicit_statuses[code] = explicit_statuses.get(code, 0) + 1
        if type(review.rating) is int and 1 <= review.rating <= 5:
            ratings[review.rating] = ratings.get(review.rating, 0) + 1
        raw = review_raw(review.raw_json)
        state = review_answer_state(review, raw)
        answer_count += int(state == "answered")
        unknown_count += int(state == "unknown")
        rating_only_count += int(state == "rating_only")
        f12 = f12_projection(raw, legacy_observed_at=review.last_seen_at)
        supplier = f12.get("supplierComplaints") if f12 else None
        complaint = supplier.get("feedbackComplaint") if isinstance(supplier, dict) else None
        status = complaint.get("status") if isinstance(complaint, dict) else None
        if supplement is not None and (not isinstance(status, str) or status.strip().casefold() in {"", "unknown", "none", "null"}):
            parent_f12 = f12_projection(review_raw(original.raw_json), legacy_observed_at=original.last_seen_at) or {}
            parent_supplier = parent_f12.get("supplierComplaints")
            parent_complaint = parent_supplier.get("feedbackComplaint") if isinstance(parent_supplier, dict) else None
            status = parent_complaint.get("status") if isinstance(parent_complaint, dict) else None
        if isinstance(status, str) and status.strip().casefold() not in {"", "unknown", "none", "null"}:
            key = status.strip()[:80]
            complaint_statuses[key] = complaint_statuses.get(key, 0) + 1
    return_count = db.scalar(select(func.count(ReturnSnapshot.id)).where(ReturnSnapshot.account_id.in_(account_ids))) or 0
    reason_groups: dict[str, dict[str, Any]] = {}
    return_statuses: dict[tuple[str, str], int] = {}
    from .return_workspace import claim_reason_label
    from .return_f12 import return_display_raw
    for claim in db.scalars(select(ReturnSnapshot).where(ReturnSnapshot.account_id.in_(account_ids))):
        original = _json_object(claim.raw_json)
        raw = return_display_raw(original, request_number=claim.request_number, rid=claim.rid)
        status_pair = (_scalar_field(raw, ("status",)) or "не передан", _scalar_field(raw, ("statusEx",)) or "не передан")
        return_statuses[status_pair] = return_statuses.get(status_pair, 0) + 1
        code = _scalar_field(raw, ("userReasonID",))
        if not code:
            continue
        group = reason_groups.setdefault(code, {"code": code, "count": 0, "labels": set()})
        group["count"] += 1
        label = claim_reason_label(claim, raw, original)
        if label:
            group["labels"].add(label.strip()[:120])
    history_count = db.scalar(select(func.count(ReturnHistorySnapshot.id)).where(ReturnHistorySnapshot.account_id.in_(account_ids))) or 0
    feed_order_count = db.scalar(select(func.count(OrderFeedSnapshot.id)).where(OrderFeedSnapshot.account_id.in_(account_ids))) or 0
    feed_status_rows = db.execute(select(OrderFeedSnapshot.status_raw, func.count(OrderFeedSnapshot.id)).where(
        OrderFeedSnapshot.account_id.in_(account_ids),
    ).group_by(OrderFeedSnapshot.status_raw)).all()
    feed_statuses = {str(status): int(count) for status, count in feed_status_rows if status}
    feed_return_count = sum(feed_statuses.get(status, 0) for status in ("return", "returnDefective"))
    official_order_count = db.scalar(select(func.count(OfficialOrderFeedSnapshot.id)).where(OfficialOrderFeedSnapshot.account_id.in_(account_ids))) or 0
    official_rating_count = db.scalar(select(func.count(ItemRatingSnapshot.id)).where(ItemRatingSnapshot.account_id.in_(account_ids))) or 0
    product_count = db.scalar(select(func.count(ProductSnapshot.id)).where(ProductSnapshot.account_id.in_(account_ids))) or 0
    rating_snapshots = db.scalars(select(ItemRatingSnapshot).where(ItemRatingSnapshot.account_id.in_(account_ids)).order_by(ItemRatingSnapshot.feedback_count.desc()).limit(30)).all()
    fg_rows = fg_analytics.products(db, account_ids, analytics_overview.Window(None, None), include_catalog=False)
    feedback_products = []
    for fg_row in fg_rows:
        if not fg_row["total_saved"]:
            continue
        sample = fg_row["sample"] or {}
        feedback_products.append({key: fg_row[key] for key in ("account_id", "nm_id", "product_name", "category", "total_saved")}
                                 | {"seller_sample_size": sample.get("total_count", 0), "counted_saved": sample.get("counted_count", 0),
                                    "counted_stars": sample.get("counted_stars", [0] * 5)})
    # Existing clients also display unfinished scans, which never count as complete coverage.
    full_feedback = db.scalars(select(SellerFeedbackSnapshot).where(
        SellerFeedbackSnapshot.account_id.in_(account_ids),
    ).order_by(SellerFeedbackSnapshot.total_count.desc(), SellerFeedbackSnapshot.account_id, SellerFeedbackSnapshot.nm_id)).all()
    question_count = db.scalar(select(func.count(QuestionSnapshot.id)).where(QuestionSnapshot.account_id.in_(account_ids))) or 0
    unanswered_question_count = db.scalar(select(func.count(QuestionSnapshot.id)).where(
        QuestionSnapshot.account_id.in_(account_ids), answer_state_sql() == "unanswered"
    )) or 0
    rated = sum(ratings.values())
    average = round(sum(rating * count for rating, count in ratings.items()) / rated, 2) if rated else None
    return {
        "counts": {
            "chats": int(chat_count),
            "unread_messages": int(unread_count),
            "reviews_saved": int(review_count),
            "review_supplements": supplement_count,
            "seller_answers_saved": int(answer_count),
            "seller_answer_percent_saved": round(100 * answer_count / review_count, 1) if review_count > unknown_count else None,
            "review_rating_only": rating_only_count, "review_unknown": unknown_count,
            "temporarily_hidden_explicit": explicit_statuses.get("temporarily_hidden", 0),
            "removed_explicit": sum(explicit_statuses.get(code, 0) for code in ("deleted_by_user", "excluded")),
            "returns_saved": int(return_count),
            "return_history_saved": int(history_count),
            "feed_orders_saved": int(feed_order_count),
            "feed_returns_saved": feed_return_count,
            "feed_return_share_saved": round(100 * feed_return_count / feed_order_count, 1) if feed_order_count else None,
            "feed_cancellations_saved": feed_statuses.get("cancel", 0),
            "official_orders_saved": int(official_order_count),
            "official_item_ratings_saved": int(official_rating_count),
            "products_saved": int(product_count),
            "questions_saved": int(question_count),
            "unanswered_questions_saved": int(unanswered_question_count),
            "unknown_question_answers": int(db.scalar(select(func.count(QuestionSnapshot.id)).where(QuestionSnapshot.account_id.in_(account_ids), answer_state_sql() == "unknown")) or 0),
            "average_saved_rating": average,
        },
        "ratings": [{"rating": score, "count": ratings.get(score, 0)} for score in range(5, 0, -1)],
        "feed_statuses": [{"status_raw": status, "count": count} for status, count in sorted(feed_statuses.items(), key=lambda pair: (-pair[1], pair[0]))],
        "complaint_statuses": [{"status_raw": status, "count": count} for status, count in sorted(complaint_statuses.items(), key=lambda pair: (-pair[1], pair[0]))],
        "return_reasons": [{"code": item["code"], "label": next(iter(item["labels"])) if len(item["labels"]) == 1 else None,
                            "count": item["count"]} for item in sorted(reason_groups.values(), key=lambda value: (-value["count"], value["code"]))[:15]],
        "return_statuses_raw": [{"status": pair[0], "status_ex": pair[1], "count": count}
                                for pair, count in sorted(return_statuses.items(), key=lambda item: (-item[1], item[0]))],
        "item_ratings": [{"account_id": row.account_id, "nm_id": row.nm_id, "title": row.title,
                          "feedback_rating": row.feedback_rating, "feedback_count": row.feedback_count,
                          "disqualified": row.disqualified, "is_shadowed": row.is_shadowed,
                          "period_start": row.period_start, "period_end": row.period_end,
                          "observed_at": _iso(row.observed_at)} for row in rating_snapshots],
        "seller_feedback_by_product": sorted(feedback_products, key=lambda item: (-item["total_saved"], item["account_id"], item["nm_id"])),
        "seller_feedback_full_by_product": [{
            "account_id": row.account_id,
            "nm_id": row.nm_id,
            "total_count": row.total_count,
            "counted_count": row.counted_count,
            "pages": row.pages,
            "complete": row.complete,
            "source": row.source,
            "observed_at": _iso(row.observed_at),
            **({"counted_stars": stars} if (stars := fg_analytics.read_counted_stars(row)) is not None else {}),
        } for row in full_feedback if fg_analytics.valid_article(row.nm_id)],
        "sources": _source_states(db, account_ids),
        "scope": "Счётчики сохранённых записей CRM, не полный отчёт Wildberries. Неполные источники уменьшают значения.",
    }
