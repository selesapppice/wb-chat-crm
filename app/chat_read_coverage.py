"""Observed changes to the local unread-chat queue. Reading alone never counts as processing."""
import json

from sqlalchemy import func, insert, select, text, update
from sqlalchemy.orm import Session

from .models import Chat, ChatReadCoverageStart, ChatUnreadInterval, Message, utcnow


def begin_read_coverage(db: Session, account_id: str):
    if db.get(ChatReadCoverageStart, account_id):
        return
    now = utcnow()
    db.add(ChatReadCoverageStart(account_id=account_id, started_at=now))
    db.flush()
    chats = db.scalars(select(Chat.id).where(
        Chat.account_id == account_id, Chat.is_demo.is_(False), Chat.unread > 0,
    ))
    open_unread_chats(db, account_id, set(chats), now)


def open_unread_chats(db: Session, account_id, chat_ids, now):
    ids = list(chat_ids)
    for offset in range(0, len(ids), 500):
        batch = ids[offset:offset + 500]
        open_ids = set(db.scalars(select(ChatUnreadInterval.chat_id).where(
            ChatUnreadInterval.account_id == account_id, ChatUnreadInterval.chat_id.in_(batch),
            ChatUnreadInterval.closed_at.is_(None),
        )))
        new_rows = [{"account_id": account_id, "chat_id": cid, "opened_at": now} for cid in batch if cid not in open_ids]
        if new_rows:
            db.execute(insert(ChatUnreadInterval), new_rows)


def chat_message_revision(db: Session, chat: Chat) -> int:
    # Insertion order also catches late events outside the newest history page.
    return db.scalar(select(func.max(Message.id)).where(
        Message.account_id == chat.account_id, Message.chat_id == chat.id)) or 0


def record_read(db: Session, chat: Chat, reader_id: int | None):
    begin_read_coverage(db, chat.account_id)
    db.execute(update(ChatUnreadInterval).where(
        ChatUnreadInterval.chat_id == chat.id, ChatUnreadInterval.account_id == chat.account_id,
        ChatUnreadInterval.closed_at.is_(None),
    ).values(closed_at=utcnow(), reader_user_id=reader_id))


def mark_read_at_revision(db: Session, chat: Chat, revision: int, reader_id: int | None, *, demo: bool) -> bool:
    """Check the displayed history under the caller's write lock before changing any balances."""
    if chat_message_revision(db, chat) != revision:
        return False
    if not chat.is_demo and not demo and chat.unread > 0:
        record_read(db, chat, reader_id)
    uid = db.info.get("reader_id")
    if uid is not None:
        # Preserve every other reader's balance when resetting the shared queue.
        if chat.unread:
            db.execute(text("""
                INSERT INTO personal_chat_reads(user_id,chat_id,offset_count)
                SELECT id,:cid,-:amount FROM users WHERE id!=:uid
                ON CONFLICT(user_id,chat_id) DO UPDATE SET offset_count=offset_count-:amount
            """), {"cid":chat.id,"uid":uid,"amount":chat.unread})
        db.execute(text("DELETE FROM personal_chat_reads WHERE user_id=:uid AND chat_id=:cid"),
                   {"uid":uid,"cid":chat.id})
    chat.unread = 0
    return True


def _personal_marks(db, account_id, ids):
    table = Chat.__table__.metadata.tables.get("personal_chat_reads")
    if table is None:
        return []
    return db.execute(select(table.c.chat_id, table.c.user_id, table.c.offset_count)
        .join(Chat, table.c.chat_id == Chat.id)
        .where(Chat.account_id == account_id, table.c.offset_count != 0,
               table.c.chat_id.in_(ids) if len(ids) <= 450 else True)).all()


def reconcile_unread(db: Session, account_id: str, chats, *, changed=(), incoming=()):
    """Project the CRM inbox from message time, never from the order WB returned pages."""
    from .chat_events import _confirmed_buyer_message

    scoped = {c.id: c for c in chats if c.account_id == account_id and not c.is_demo}
    if not scoped:
        return set()
    marks = _personal_marks(db, account_id, list(scoped))
    marked = {m.chat_id for m in marks}
    targets = {cid: c for cid,c in scoped.items() if c.unread or cid in changed or cid in marked}
    if not targets:
        return set()
    begin_read_coverage(db, account_id)
    db.flush()
    start = db.get(ChatReadCoverageStart, account_id).started_at.replace(tzinfo=None)
    now = utcnow()
    counts = dict.fromkeys(targets, 0)
    before_read = dict.fromkeys(marked, 0)
    fresh = dict.fromkeys(marked, 0)
    new_ids = {m.id for m in incoming} if marked else set()
    ids = list(targets)
    for offset in range(0, len(ids), 450):
        batch = ids[offset:offset+450]
        # Automatic queue corrections have no reader. A delayed buyer event after
        # a seller reply must still count even if it arrived on the next page.
        cutoff = dict(db.execute(select(
            ChatUnreadInterval.chat_id, func.max(ChatUnreadInterval.closed_at)
        ).where(ChatUnreadInterval.account_id == account_id,
                ChatUnreadInterval.chat_id.in_(batch),
                ChatUnreadInterval.closed_at.is_not(None),
                ChatUnreadInterval.reader_user_id.is_not(None)).group_by(ChatUnreadInterval.chat_id)).all())
        rows = db.execute(select(
            Message.id, Message.chat_id, Message.occurred_at, Message.sender, Message.raw_json, Message.delivery_status
        ).where(Message.account_id == account_id, Message.chat_id.in_(batch),
                Message.occurred_at > start, Message.sender.in_(("buyer", "seller")),
                Message.delivery_status.in_(("received", "sent")))
            .order_by(Message.chat_id, Message.occurred_at.desc(), Message.sender.desc(), Message.id.desc()))
        answered = set()
        for mid, cid, at, sender, raw, status in rows:
            if cid in answered:
                continue
            if status == "sent" and sender == "seller":
                answered.add(cid)
                continue
            try:
                event = json.loads(raw or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(event, dict):
                continue
            if sender == "seller":
                if str(event.get("eventType") or "message").lower() == "message":
                    answered.add(cid)
            elif not event or _confirmed_buyer_message(event, targets[cid].wb_chat_id):
                if at.replace(tzinfo=None) > cutoff.get(cid, start).replace(tzinfo=None):
                    counts[cid] += 1
                    if cid in marked and mid in new_ids:
                        fresh[cid] += 1
                elif cid in marked:
                    before_read[cid] += 1

    # A bulk read credits only messages present when that user clicked.
    # A negative offset preserves another operator's still unseen messages.
    # In either case drop only history outside the active conversation tail.
    adjusted = set()
    for cid, uid, offset in marks:
        if cid not in targets:
            continue
        if offset < 0:
            current = max(offset, -before_read[cid])
        else:
            current = max(0, counts[cid] - fresh[cid] - max(0, targets[cid].unread - offset))
        if current != offset:
            table = Chat.__table__.metadata.tables["personal_chat_reads"]
            db.execute(update(table).where(table.c.user_id == uid, table.c.chat_id == cid,
                                           table.c.offset_count == offset).values(offset_count=current))
            adjusted.add(cid)

    modified = {cid for cid, chat in targets.items() if chat.unread != counts[cid]}
    for cid in modified:
        targets[cid].unread = counts[cid]
    closed = [cid for cid in modified if not counts[cid]]
    for offset in range(0, len(closed), 450):
        db.execute(update(ChatUnreadInterval).where(
            ChatUnreadInterval.account_id == account_id,
            ChatUnreadInterval.chat_id.in_(closed[offset:offset+450]),
            ChatUnreadInterval.closed_at.is_(None)
        ).values(closed_at=now))
    open_unread_chats(db, account_id, {cid for cid in modified if counts[cid]}, now)
    return modified | adjusted
