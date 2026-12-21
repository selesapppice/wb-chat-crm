"""Counts only explicit WB read marks on saved records, separately per seller."""
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from .models import Chat, Message, ReviewSnapshot
from .question_repository import QuestionSnapshot


def personal_unread(db):
    from .models import PersonalChatRead as Mark
    uid = db.info.get("reader_id")
    if uid is None:
        return Chat.unread
    offset = select(Mark.offset_count).where(
        Mark.user_id == uid, Mark.chat_id == Chat.id
    ).correlate(Chat).scalar_subquery()
    return func.max(0, Chat.unread - func.coalesce(offset, 0))


def personal_counts(db, chats):
    ids = [c.id for c in chats]
    return dict(db.execute(select(Chat.id, personal_unread(db)).where(Chat.id.in_(ids))).all()) if ids else {}


def saved_chat_counts(db: Session, account_ids, *, include_demo: bool):
    counts = {account_id: (0, 0) for account_id in account_ids}
    if counts:
        query = select(Chat.account_id, func.count(), func.sum(personal_unread(db))).where(Chat.account_id.in_(counts))
        if not include_demo:
            query = query.where(Chat.is_demo.is_(False))
        for account, total, unread in db.execute(query.group_by(Chat.account_id)):
            counts[account] = (total, int(unread or 0))
    return counts


def _summaries(db, model, unread, known, account_ids, include_last_seen):
    query = select(model.account_id, func.count(), func.sum(case((unread, 1), else_=0)),
                   func.sum(case((known, 1), else_=0))).where(model.account_id.in_(account_ids)).group_by(model.account_id)
    if include_last_seen:
        query = query.add_columns(func.max(model.last_seen_at).label("last_seen"))
    result = {}
    for row in db.execute(query):
        account, total, unread_count, known_count = row[:4]
        summary = {"unread": unread_count, "known": known_count, "total": total}
        if include_last_seen:
            summary["last_seen_at"] = row.last_seen.isoformat() if row.last_seen else None
        result[account] = summary
    return result


def saved_read_counts(db: Session, account_ids, *, include_last_seen=False):
    from .response_cache import get_or_compute
    from .review_units import REVIEW_CACHE_SECONDS, review_revision
    counts = {account_id: {kind: {"unread": 0, "known": 0, "total": 0} for kind in ("reviews", "questions")}
              for account_id in account_ids}
    if not counts:
        return counts
    raw = ReviewSnapshot.raw_json
    mark = case((func.json_valid(raw) == 1, func.json_type(raw, "$.wasViewed")), else_=None)
    # Parsing every review's JSON took over a second on 4 cabinets; this is polled every 2 s.
    for account in counts:
        summary = get_or_compute(
            db, ("review_read_counts", account, include_last_seen), [account],
            lambda account=account: _summaries(db, ReviewSnapshot, mark == "false", mark.in_(("true", "false")),
                                               [account], include_last_seen).get(account),
            ttl=REVIEW_CACHE_SECONDS, current=review_revision(db, account))
        if summary:
            counts[account]["reviews"] = dict(summary)
    questions = _summaries(db, QuestionSnapshot, QuestionSnapshot.was_viewed.is_(False),
                           QuestionSnapshot.was_viewed.is_not(None), list(counts), include_last_seen)
    for account, summary in questions.items():
        counts[account]["questions"] = summary
    return counts


def buyer_message_watermarks(db: Session, account_ids, *, include_demo: bool):
    result = {}
    for account in account_ids:
        query = select(Message.id, Message.occurred_at).join(Chat,
            (Chat.id == Message.chat_id) & (Chat.account_id == Message.account_id)).where(
            Message.account_id == account, Message.sender == "buyer")
        if not include_demo:
            query = query.where(Chat.is_demo.is_(False))
        row = db.execute(query.order_by(Message.occurred_at.desc(), Message.id.desc()).limit(1)).first()
        if row:
            result[account] = f"{row.occurred_at.isoformat()}:{row.id}"
    return result
