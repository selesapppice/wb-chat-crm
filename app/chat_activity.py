"""One read-only message clock for WB list order, filters, cursors and details.

Older imports used the fetch time as Chat.updated_at. Preserve the stored rows
and use the indexed last dated event or the newer WB lastMessage instead.
"""
import json
from datetime import datetime

from sqlalchemy import DateTime, case, func, select

from .models import Chat, Message
from .services import _known_datetime

# A cursor needs a comparable key even when WB supplied no clock at all.
UNDATED = datetime(1970, 1, 1)


def _obj(raw):
    try:
        value = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _stamp(data, keys):
    for key in keys:
        v = data.get(key)
        if isinstance(v, str) and len(v) <= 10 and not (v.isascii() and v.isdecimal()):
            continue
        try:
            t = _known_datetime(v)
        except (OverflowError, ValueError, OSError):
            continue
        if t and t.year >= 2000:
            return t.replace(tzinfo=None)
    return None


def snapshot(data):
    last = data.get("lastMessage")
    if isinstance(last, dict):
        stamp = _stamp(last, ("addTimestamp", "addTime", "date", "timestamp"))
        if stamp:
            return stamp, last.get("text") if isinstance(last.get("text"), str) else ""
    return _stamp(data, ("lastMessageTime", "addTimestamp", "updatedAt", "date")), None


def _dated(raw):
    if not raw or raw == "{}":
        return True  # Local messages and older, already normalized records.
    event = _obj(raw)
    return _stamp(event, ("addTimestamp", "addTime", "eventDate", "createdAt", "date", "timestamp")) is not None


def _clock(raw, event_time, stored):
    data = _obj(raw) if raw and raw != "{}" else {}
    stamp, _ = snapshot(data)
    if stamp:
        return max(stamp.isoformat(" ", timespec="microseconds"), event_time or "")
    if event_time:
        return event_time
    if not data and raw in ("{}", "", None):
        return stored  # Legacy local entries without WB metadata.
    return UNDATED.isoformat(" ", timespec="microseconds")


def _latest(column):
    return (select(column)
            .where(Message.chat_id == Chat.id, Message.account_id == Chat.account_id,
                   (Message.delivery_status != "received") | (func.crm_event_dated(Message.raw_json) == 1))
            .order_by(Message.occurred_at.desc(), Message.id.desc())
            .limit(1).correlate(Chat).scalar_subquery())


def activity_column(db):
    connection = db.connection()
    if connection.dialect.name != "sqlite":
        return Chat.updated_at
    if not connection.info.get("crm_activity_v1"):
        driver = connection.connection.driver_connection
        driver.create_function("crm_chat_clock", 3, _clock, deterministic=True)
        driver.create_function("crm_event_dated", 1, _dated, deterministic=True)
        connection.info["crm_activity_v1"] = True
    return case((Chat.is_demo.is_(True), Chat.updated_at),
                else_=func.crm_chat_clock(Chat.raw_json, _latest(Message.occurred_at),
                                          Chat.updated_at, type_=DateTime()))


def visible_activity(db, chats):
    """Fetch preview text only for the visible window, never per chat."""
    if not chats or db.get_bind().dialect.name != "sqlite":
        return {}
    activity_column(db)
    rows = db.execute(select(Chat.id, Message.occurred_at, Message.text)
                      .select_from(Chat).outerjoin(Message, Message.id == _latest(Message.id))
                      .where(Chat.id.in_([c.id for c in chats]))).all()
    lookup = {i: (stamp, text) for i, stamp, text in rows}
    result = {}
    for chat in chats:
        if chat.is_demo:
            continue
        event, text = lookup.get(chat.id, (None, None))
        raw = chat.raw_json
        stamp, preview = snapshot(_obj(raw))
        if event and (not stamp or event >= stamp):
            result[chat.id] = (event, text or "")
        elif stamp:
            result[chat.id] = (stamp, chat.preview if preview is None else preview)
        elif raw not in ("{}", "", None):
            result[chat.id] = (None, chat.preview)
    return result
