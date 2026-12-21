"""Read one current CRM record in the caller's transaction for a manual draft."""
import json
from datetime import timezone
from hashlib import sha256

from sqlalchemy import event, select, union

from .chat_events import matches_buyer_text
from .models import (
    CabinetReadBinding, CabinetRegistration, Chat, InternalWbAccountBinding,
    Message, ReviewSnapshot,
)
from .question_answer_evidence import answer_state
from .question_repository import QuestionSnapshot
from .review_catalog import product_cards, product_fields
from .review_details import review_details
from .review_f12 import f12_projection, review_raw, valid_feedback_id


def _require(ok, reason="invalid_record"):
    if not ok:
        raise ValueError(reason)


def _sid_hash(db, account):
    binding = InternalWbAccountBinding
    values = db.scalars(union(
        select(CabinetRegistration.supplier_id).where(CabinetRegistration.account_id == account),
        select(CabinetReadBinding.supplier_id).where(CabinetReadBinding.account_id == account),
        select(binding.supplier_id).where(binding.account_id == account, binding.confirmed_at.is_not(None)),
    ))
    ids = {value.lower() if isinstance(value, str) else "" for value in values}
    _require(len(ids) == 1, "out_of_scope")
    sid = ids.pop()
    _require(sid and sid == sid.strip(), "out_of_scope")
    return sha256(sid.encode()).hexdigest()


def _article(value):
    text = str(value)
    _require(text.isascii() and text.isdecimal() and len(text) <= 18 and int(text) > 0)
    return int(text)


def _iso(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _unanswered(state):
    _require(state != "answered", "answer_present")
    _require(state == "unanswered")


def _excluded(value):
    if isinstance(value, dict) and value.get("isExcluded") is False:
        return False
    return bool(value.strip()) if isinstance(value, str) else bool(value)


def _review(db, row, *, sol=False):
    data = review_raw(row.raw_json)
    _require(data.get("id", row.feedback_id) == row.feedback_id)
    saved = data.get("answer")
    _require(not row.seller_answer_text and row.seller_answer_status in (None, "", "none")
             and data.get("isAnswered") is not True
             and (saved is None or (isinstance(saved, dict) and not saved.get("text")
                                    and not saved.get("answerText") and saved.get("state") in (None, "", "none"))),
             "answer_present")
    details = review_details(db, [row])[row.id]
    _unanswered(details["answer_state"])
    seller = f12_projection(data) or {}
    info = review_raw(seller.get("feedbackInfo"))
    _require(details["feedback_role"] != "original" and not data.get("childFeedbackId")
             and not seller.get("childFeedbackId"), "superseded")
    complaint = (details["complaint_status_raw"] or "").strip().casefold()
    _require(row.status_code not in {"temporarily_hidden", "deleted_by_user", "unpublished",
                                     "complaint_approved", "excluded"}
             and complaint not in {"approved", "accepted", "одобрена", "одобрено", "жалоба одобрена"}
             and not any(data.get(key) is True for key in ("isDeleted", "deletedByUser", "complaintApproved", "isComplaintApproved"))
             and not any(data.get(key) is False for key in ("isPublished", "visible"))
             and not any(item.get("isHidden") not in (False, None)
                         or _excluded(item.get("excludedFromRating")) or _excluded(item.get("excludeFromRating"))
                         for item in (data, info)), "hidden_review")
    state = data.get("state")
    visible = state in (None, "none", "wbRu") and (
        state == "wbRu" or (row.status_explicit and row.status_code == "visible")
        or info.get("isHidden") is False or data.get("isHidden") is False
        or data.get("visible") is True or data.get("isPublished") is True)
    # Sol verifies WB visibility itself. Explicit negatives and conflicts above always win.
    _require(visible or (sol and state in (None, "none")), "visibility_unknown")

    nm = _article(row.nm_id)
    official = review_raw(data.get("productDetails"))
    internal = review_raw(seller.get("productInfo"))
    for value in (official.get("nmId"), official.get("nmID"), internal.get("nmId"), internal.get("wbArticle")):
        _require(value in (None, "") or str(value) == str(nm))
    key = row.account_id, row.nm_id
    product = product_fields(data, product_cards(db, [key]).get(key, {}))
    title, sku = product["product_name"], product["supplier_article"]
    parent = data.get("parentFeedbackId") or seller.get("parentFeedbackId") or None
    _require(parent is None or (valid_feedback_id(parent) and parent != row.feedback_id))
    texts = {field: details[field] for field in ("text", "pros", "cons")}
    _require(all(v is None or isinstance(v, str) for v in texts.values())
             and any((v or "").strip() for v in texts.values()))
    rating = details["rating"]
    _require(type(rating) is int and 1 <= rating <= 5)
    # Construct a new allowlisted card. Never pass the source JSON, buyer, media or order data.
    raw = dict(texts, id=row.feedback_id, state=state, productValuation=rating, answer=None,
               parentFeedbackId=parent, productDetails=dict(nmId=nm, supplierArticle=sku, productName=title))
    return dict(вид="feedback", nm_id=nm, текст=texts["text"], товар=title, артикул_продавца=sku,
                оценка=rating, raw=raw, visible_confirmed=visible, состояние_обращения=None,
                родитель_wb_id=parent, потомок_wb_id=None, создан_wb=_iso(row.review_created_at))


def _question(row):
    _unanswered(answer_state(row))
    _require(not row.answer_created_at, "answer_present")
    _require(row.text and row.text.strip())
    return dict(вид="question", nm_id=_article(row.nm_id), текст=row.text, товар=row.product_name,
                артикул_продавца=row.supplier_article, создан_wb=_iso(row.question_created_at),
                состояние_обращения=row.state if row.state in ("none", "wbRu", "suppliersPortalSynch") else None)


def _chat(db, row):
    _require(not row.is_demo, "out_of_scope")
    message = db.scalar(select(Message).where(
        Message.chat_id == row.id, Message.account_id == row.account_id,
    ).order_by(Message.occurred_at.desc(), Message.id.desc()).limit(1))
    _require(message is not None)
    _require(message.sender != "seller", "answer_present")
    _require(message.sender == "buyer" and message.wb_event_id.strip() and message.text.strip()
             and message.occurred_at is not None)
    try:
        event = json.loads(message.raw_json or "{}")
    except (ValueError, TypeError):
        raise ValueError("invalid_record") from None
    _require(matches_buyer_text(event, row.wb_chat_id, message))
    return dict(вид="chat", nm_id=_article(row.article), текст=message.text, товар=row.product,
                артикул_продавца=row.seller_article, chat_id=row.wb_chat_id, event_id=message.wb_event_id,
                время=_iso(message.occurred_at), отправитель="client")


def _refresh(query):
    # This applies to the nested review_details and product_cards reads too.
    query.update_execution_options(populate_existing=True, autoflush=False)


def project(db, identity, *, sol=False) -> dict:
    """Caller owns access checks, transaction, repeat verification and payment."""
    account, operation, wb_id = identity.account_id, identity.operation, identity.wb_id
    models = {"review": (ReviewSnapshot, ReviewSnapshot.feedback_id),
              "question": (QuestionSnapshot, QuestionSnapshot.question_id), "chat": (Chat, Chat.wb_chat_id)}
    _require(operation in models and account and account != "all", "out_of_scope")
    _require(isinstance(wb_id, str) and wb_id.strip() and wb_id == wb_id.strip())
    model, key = models[operation]
    event.listen(db, "do_orm_execute", _refresh)
    try:
        sid_hash = _sid_hash(db, account)
        row = db.scalar(select(model).where(model.account_id == account, key == wb_id))
        _require(row is not None and row.id > 0)
        if operation == "review":
            fields = _review(db, row, sol=sol)
        elif operation == "question":
            fields = _question(row)
        else:
            fields = _chat(db, row)
        return dict(fields, account_id=account, operation=operation, wb_id=wb_id, sid_hash=sid_hash,
                    source="crm", source_id=row.id, id=None, отвечено=False, ответ_текст=None, ответ_состояние=None)
    finally:
        event.remove(db, "do_orm_execute", _refresh)
