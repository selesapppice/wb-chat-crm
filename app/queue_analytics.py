"""Distinct unread queues and actual CRM reads over a half-open observation window."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from sqlalchemy import func, select

from .models import Chat, ChatReadCoverageStart, ChatUnreadInterval, SyncLog
from .chat_sync_metrics import GAP_SECONDS
from .staff_work import _item, _utc, _within


QUEUE_LABELS = {
    "opening": "Был непрочитанным к началу периода",
    "entered": "Стал непрочитанным за период",
    "repeated": "Был в очереди на начало и снова стал непрочитанным",
    "baseline": "Уже был непрочитанным при запуске наблюдения",
    "ending": "Остался непрочитанным на конец периода",
    "unread": "Был в непрочитанной очереди CRM",
    "read": "Прочитан в CRM после новых сообщений",
}


@dataclass
class Queue:
    first: dict = field(default_factory=dict)
    opening: dict = field(default_factory=dict)
    baseline: dict = field(default_factory=dict)
    entered: dict = field(default_factory=dict)
    ending: dict = field(default_factory=dict)
    readers: dict = field(default_factory=lambda: defaultdict(dict))

    def add(self, row, start, through, observed):
        key = row.account_id, row.chat_id
        opened = _utc(row.opened_at)
        closed = _utc(row.closed_at) if row.closed_at else None
        self.first[key] = min(opened, self.first.get(key, opened))
        if start and opened < start:
            self.opening[key] = opened
        elif opened == observed:
            # The bootstrap is a snapshot of an existing queue, not a new arrival.
            self.baseline[key] = opened
        else:
            self.entered[key] = min(opened, self.entered.get(key, opened))
        if not closed or closed >= through:
            self.ending[key] = opened
        elif row.reader_user_id is not None and _within(closed, start, through):
            # A synced seller reply can resolve a queue entry without an operator read.
            people = self.readers[key]
            uid = row.reader_user_id
            people[uid] = max(people.get(uid, closed), closed)

    def select_rows(self, measure, complete, known_end, employee_id):
        if measure == "read":
            if employee_id is None:
                return {key: max(people.values()) for key, people in self.readers.items()}
            uid = employee_id or None
            return {key: people[uid] for key, people in self.readers.items() if uid in people}
        if measure == "unread":
            return self.first
        if measure == "repeated":
            return {key: self.entered[key] for key in self.opening.keys() & self.entered.keys()} if complete else {}
        if (measure == "opening" and not complete) or (measure == "ending" and not known_end):
            return {}
        return getattr(self, measure) if measure in QUEUE_LABELS else {}


def _source_context(db, accounts, start, through):
    """A local queue can be observed while WB polling is interrupted, e.g. during sleep."""
    last = {account: start for account in accounts}
    seen = set()
    longest = 0.0
    end = SyncLog.finished_at
    query = select(SyncLog.account_id, end).where(
        SyncLog.account_id.in_(accounts), SyncLog.status == "success", SyncLog.started_at <= end,
        end >= start, end < through, SyncLog.error.is_(None) | (SyncLog.error == ""),
    ).order_by(SyncLog.account_id, end)
    for account, stamp in db.execute(query.execution_options(yield_per=1000)):
        stamp = _utc(stamp)
        longest = max(longest, (stamp - last[account]).total_seconds())
        last[account] = stamp
        seen.add(account)
    # Report only the part of a gap inside this window. With no successful
    # observations, distinguish missing evidence from an identified outage.
    for account in seen:
        longest = max(longest, (through - last[account]).total_seconds())
    return {"without_checks": len(last) - len(seen),
            "longest_pause_seconds": round(longest) if longest > GAP_SECONDS else None}


def queue_metrics(db, accounts, start, end, now, employee_id, kind, measure):
    now = _utc(now)
    through = min(now, end) if end else now
    starts = {key: _utc(stamp) for key, stamp in db.execute(select(
        ChatReadCoverageStart.account_id, ChatReadCoverageStart.started_at
    ).where(ChatReadCoverageStart.account_id.in_(accounts)))}
    common = max(starts.values(), default=None) if len(starts) == len(accounts) else None
    valid = start is None or start < through
    known_end = bool(valid and common and common < through)
    complete = bool(known_end and start and common <= start)
    event = ChatUnreadInterval
    q = select(event.account_id, event.chat_id, event.opened_at, event.closed_at, event.reader_user_id).join(
        Chat, (Chat.id == event.chat_id) & (Chat.account_id == event.account_id)
    ).where(event.account_id.in_(accounts), Chat.is_demo.is_(False), event.opened_at < through)
    if start:
        # A read exactly at start clears a chat carried in from the previous period.
        q = q.where(event.closed_at.is_(None) | (event.closed_at >= start))
    queue = Queue()
    if valid:
        for row in db.execute(q):
            queue.add(row, start, through, starts.get(row.account_id))
    read_by = defaultdict(int)
    for people in queue.readers.values():
        for uid in people:
            read_by[uid] += 1
    read = len(queue.readers) if employee_id is None else read_by[employee_id or None]
    current = db.scalar(select(func.count(Chat.id)).where(Chat.account_id.in_(accounts),
                                                           Chat.is_demo.is_(False), Chat.unread > 0))
    size = len(queue.first)
    result = {
        "unread_chats": size, "read_chats": read,
        "opening_chats": len(queue.opening) if complete else None,
        "baseline_chats": len(queue.baseline), "entered_chats": len(queue.entered),
        "repeated_chats": len(queue.opening.keys() & queue.entered.keys()) if complete else None,
        "ending_chats": len(queue.ending) if known_end else None, "current_unread_chats": current,
        "percent": round(read * 100 / size, 1) if complete and size and kind in (None, "chat") else None,
        "source_context": _source_context(db, accounts, start, through) if complete else None,
        "complete": complete, "observed_since": common.isoformat() if common else None,
        "observed_through": through.isoformat(), "known_accounts": len(starts),
    }
    return result, read_by, queue, queue.select_rows(measure, complete, known_end, employee_id)


def queue_page(db, queue, selection, names, employee_id, measure, page, page_size):
    # Fetch display identifiers only for the requested page, even on the first import.
    ordered = sorted(selection, key=lambda key: (selection[key], key), reverse=True)
    keys = ordered[(page-1)*page_size:page*page_size]
    ids = dict(db.execute(select(Chat.id, Chat.wb_chat_id).where(Chat.id.in_([cid for _, cid in keys]))).all())
    items = []
    for key in keys:
        account, cid = key
        people = queue.readers.get(key, {}) if measure == "read" else {}
        if measure == "read" and employee_id is not None:
            uid = employee_id or None
            people = {uid: people[uid]}
        users = sorted(people, key=lambda uid: (uid is None, uid or 0))
        reader = users[0] if len(users) == 1 else None
        item = _item(account, "chat", ids[cid], reader, selection[key], QUEUE_LABELS[measure], chat_id=cid)
        item.update(employee_name=", ".join(names.get(uid, "Автор не установлен") for uid in users) or None,
                    employee_ids=users, opened_at=queue.first[key].isoformat(),
                    read_at=max(people.values()).isoformat() if people else None,
                    at=selection[key].isoformat())
        items.append(item)
    return items
