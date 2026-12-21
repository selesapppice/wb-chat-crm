"""Incremental, read-only WB list traversal. Each accepted page commits with its cursor."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert

from .models import SyncState, utcnow


# The question endpoint limits take + skip; the feedback endpoint limits skip itself.
_QUESTION_WINDOW = 10_000
_FEEDBACK_MAX_SKIP = 199_990
_RECHECK_SECONDS = 24 * 60 * 60
_SHIFT_RECHECK_SECONDS = 5 * 60
_RECENT_OVERLAP = 2 * 24 * 60 * 60
_FULL_EVERY = 7 * 24 * 60 * 60
_ACCESS_PAUSE = {"http401", "http403", "http429"}
_BLOCK = {
    "limit": "Достигнута предельная глубина WB. Полнота записей на границе страницы не подтверждена.",
    "repeat": "WB повторил страницу при увеличенном смещении. Полнота истории не подтверждена.",
    "range": "Даты страницы вышли за запрошенный интервал WB. Полнота истории не подтверждена.",
    "shift": "Состав списка WB изменился на границе страниц. Требуется повторное чтение интервала.",
}


@dataclass
class _Lane:
    phase: str = "new"
    end: int | None = None
    skip: int = 0
    sig: str = ""
    edge: str = ""
    offset_only: bool = False
    block: str | None = None
    retry: int = 0


@dataclass
class _Pass:
    nonce: str = field(default_factory=lambda: uuid4().hex[:16])
    turn: int = 0
    pages: int = 0
    lanes: list[_Lane] = field(default_factory=lambda: [_Lane(), _Lane()])
    errors: dict[str, str] = field(default_factory=dict)
    last: list | None = None
    start: int = 0
    since: int | None = None
    full: int | None = None

    def dump(self):
        data = {"v": 1, **asdict(self)}
        defaults = asdict(_Lane())
        data["lanes"] = [{k: v for k, v in lane.items() if v != defaults[k]} for lane in data["lanes"]]
        return json.dumps(data, separators=(",", ":"))

    @classmethod
    def load(cls, cursor):
        try:
            data = json.loads(cursor)
            if (data["v"] != 1 or not re.fullmatch(r"[a-f0-9]{16}", data["nonce"])
                    or type(data["turn"]) is not int or data["turn"] not in range(4)
                    or type(data["pages"]) is not int or not 0 <= data["pages"] < 10**16
                    or len(data["lanes"]) != 2 or not isinstance(data["errors"], dict)):
                return None
            lanes = [_Lane(**item) for item in data["lanes"]]
            for lane in lanes:
                if (lane.phase not in {"new", "active", "done", "blocked"}
                        or lane.end is not None and (type(lane.end) is not int or not 0 <= lane.end < 253402300800)
                        or type(lane.skip) is not int or not 0 <= lane.skip <= max(_FEEDBACK_MAX_SKIP, _QUESTION_WINDOW)
                        or type(lane.offset_only) is not bool
                        or not all(re.fullmatch(r"(?:[a-f0-9]{16})?", v) for v in (lane.sig, lane.edge))
                        or lane.block is not None and lane.block not in _BLOCK
                        or (lane.phase == "blocked") != (lane.block is not None)
                        or type(lane.retry) is not int or not 0 <= lane.retry < 10**12):
                    return None
            for slot, code in data["errors"].items():
                if slot not in {"0", "1", "2", "3"} or not re.fullmatch(r"read|format|local|http[45]\d\d", code):
                    return None
            last = data.get("last")
            if last is not None and (not isinstance(last, list) or len(last) != 3 or type(last[0]) is not int
                                     or not 0 <= last[0] < 253402300800000 or type(last[1]) is not int
                                     or not 0 <= last[1] <= 10000 or type(last[2]) is not bool):
                return None
            for key in ("start", "since", "full"):
                value = data.get(key)
                if key == "start" or value is not None:
                    if type(value) is not int or not 0 <= value < 253402300800:
                        return None
            return cls(data["nonce"], data["turn"], data["pages"], lanes, data["errors"], last,
                       data["start"], data.get("since"), data.get("full"))
        except (KeyError, ValueError, TypeError, RecursionError):
            return None


def _finished(cursor):
    try:
        data = json.loads(cursor)
        if (data["v"] == 1 and data["done"] is True and data["mode"] in ("full", "incremental")
                and all(type(data[k]) is int and 0 <= data[k] < 253402300800 for k in ("water", "full"))):
            return data
    except (ValueError, KeyError, TypeError, RecursionError):
        pass
    return None


def _iso(second):
    return datetime.fromtimestamp(second, tz=timezone.utc).isoformat() if second is not None else None


def paging_progress(cursor):
    """Public, non-sensitive progress for this pass; page count resets after completion."""
    progress = _Pass.load(cursor) if cursor else None
    finished = _finished(cursor) if cursor and progress is None else None
    blocked = []
    if progress:
        for answered, lane in enumerate(progress.lanes):
            if lane.block:
                blocked.append({"answered": bool(answered), "date_to": _iso(lane.end), "reason": _BLOCK[lane.block]})
    latest = progress.last if progress else None
    full, mode = None, None
    if finished:
        full, mode = finished["full"], finished["mode"]
    elif progress:
        full = progress.full
        mode = "incremental" if progress.since is not None else "full"
    return {"history_pending": bool(cursor) and not finished, "history_blocked": bool(blocked),
            "pages_read": progress.pages if progress else 0, "blocked_reason": blocked[0]["reason"] if blocked else None,
            "blocked_groups": blocked,
            "last_page_at": _iso(latest[0] / 1000) if latest else None,
            "last_page_count": latest[1] if latest else None, "last_page_changed": latest[2] if latest else None,
            "mode": mode, "last_full_at": _iso(full)}


def _when(clock):
    value = clock() if callable(clock) else clock
    value = value or utcnow()
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _second(row):
    value = row.get("createdDate")
    if not isinstance(value, str):
        return None
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if date.tzinfo and date.year >= 1970:
            return int(date.timestamp())
    except (ValueError, OverflowError, OSError):
        pass
    return None


class _InvalidPage(Exception):
    pass


def _identifiers(rows, take):
    if not isinstance(rows, list) or len(rows) > take:
        raise _InvalidPage
    ids = []
    for row in rows:
        key = row.get("id") if isinstance(row, dict) else None
        if not isinstance(key, str) or not key.strip():
            raise _InvalidPage
        ids.append(key)
    if len(set(ids)) != len(ids):
        raise _InvalidPage
    return ids


def _error_code(error):
    if isinstance(error, _InvalidPage):
        return "format"
    status = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
    if status is None:
        match = re.match(r"WB API\s+(\d{3})\b", str(error))
        status = int(match.group(1)) if match else None
    return f"http{status}" if isinstance(status, int) and 400 <= status <= 599 else "read"


def _error_text(code):
    if code.startswith("http"):
        return f"WB API {code[4:]}. Страница не получена."
    if code == "format":
        return "WB вернул неполную или некорректную страницу списка."
    if code == "local":
        return "Не удалось сохранить страницу в локальной базе."
    return "Не удалось прочитать страницу списка WB."


def _block(lane, reason, now):
    lane.phase = "blocked"
    lane.block = reason
    lane.sig = lane.edge = ""
    lane.retry = now + (_SHIFT_RECHECK_SECONDS if reason == "shift" else _RECHECK_SECONDS)


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def _advance(lane, rows, ids, take, source, now, since, head):
    seconds = [_second(row) for row in rows]
    if lane.end is not None and any(sec is not None and sec > lane.end for sec in seconds):
        _block(lane, "range", now)
        return
    signature = _hash(json.dumps(sorted(ids)))
    if lane.skip and lane.sig == signature and len(rows) == take:
        _block(lane, "repeat", now)
        return
    if lane.edge and (not ids or _hash(ids[0]) != lane.edge):
        _block(lane, "shift", now)
        return
    ordered = None not in seconds and seconds == sorted(seconds, reverse=True)
    if not head and since is not None and any(sec is not None and sec < since for sec in seconds):
        _block(lane, "range", now)
        return
    if len(rows) < take or (head and since is not None and ordered and seconds[-1] < since):
        lane.phase = "done"
        lane.sig = lane.edge = ""
        return
    lane.sig = signature
    lane.phase = "active"
    # WB sorts by createdDate descending. Re-read the boundary second, including fractions.
    # For older responses lacking an unambiguous date, stay in the same list and use offsets.
    if not ordered:
        lane.offset_only = True
    if not lane.offset_only:
        next_end = seconds[-1] + 1
        if lane.end is None or next_end < lane.end:
            lane.end = next_end
            lane.skip = 0
            lane.edge = ""
            return
    # Keep one shared ID across offset pages to detect deletion/reordering during a pause.
    # Only the hash of this boundary is persisted; a one-item request cannot overlap.
    next_skip = lane.skip + max(1, len(rows) - 1)
    if source == "questions" and next_skip >= _QUESTION_WINDOW:
        _block(lane, "limit", now)
    elif source == "feedbacks" and lane.skip == _FEEDBACK_MAX_SKIP:
        _block(lane, "limit", now)
    else:
        bounded = min(next_skip, _FEEDBACK_MAX_SKIP) if source == "feedbacks" else next_skip
        position = bounded - lane.skip
        lane.edge = _hash(ids[position]) if position < len(ids) else ""
        lane.skip = bounded


def _paused_slot(progress):
    return next((int(slot) for slot, code in progress.errors.items() if code in _ACCESS_PAUSE), None)


def _next_slot(progress, visited, now):
    # Alternating fresh reads and saved history also works with a single request per run.
    # The caller already waited out a token-wide quota/access failure. Retry its exact
    # page first: a successful unrelated head must not move that old failure timestamp.
    paused = _paused_slot(progress)
    if paused is not None and paused not in visited:
        return paused
    for delta in range(4):
        slot = (progress.turn + delta) % 4
        lane = progress.lanes[slot % 2]
        if slot in visited:
            continue
        if slot >= 2:
            if lane.phase == "blocked" and now >= lane.retry:
                lane.phase, lane.block, lane.skip, lane.sig, lane.retry = "active", None, 0, "", 0
            if lane.phase != "active":
                continue
        return slot
    return None


def _status(progress):
    if progress.errors:
        paused = _paused_slot(progress)
        code = progress.errors[str(paused)] if paused is not None else next(iter(progress.errors.values()))
        return "error", _error_text(code)
    for lane in progress.lanes:
        if lane.block:
            return "partial", _BLOCK[lane.block]
    if all(lane.phase == "done" for lane in progress.lanes):
        return "success", None
    return "running", None


def _write(session, identity, previous, **values):
    # Claim the exact checkpoint before projecting rows; another successful reader wins.
    result = session.execute(update(SyncState).where(*identity, SyncState.cursor == previous)
                             .values(**values).execution_options(synchronize_session=False))
    return result.rowcount == 1


def _commit(session):
    session.commit()
    session.expire_all()


async def sync_feedback_pages(session, account_id, source, fetch_page, apply_page, *,
                              page_size=100, page_budget=4, now=None):
    """fetch_page returns one validated WB list; apply_page projects it without committing.

    Owns the transaction of a dedicated sync session. No DB transaction spans an API wait.
    Both return values and SyncState.last_result_count count unique IDs accepted in this call.
    """
    if source not in {"questions", "feedbacks"}:
        raise ValueError("Unsupported WB source")
    max_take = 5000 if source == "feedbacks" else _QUESTION_WINDOW
    if type(page_size) is not int or not 1 <= page_size <= max_take:
        raise ValueError("Invalid WB page size")
    if type(page_budget) is not int or page_budget < 1:
        raise ValueError("Invalid WB page budget")

    identity = (SyncState.account_id == account_id, SyncState.source == source)
    session.execute(insert(SyncState).values(account_id=account_id, source=source)
                    .on_conflict_do_nothing(index_elements=["account_id", "source"]))
    previous = session.scalar(select(SyncState.cursor).where(*identity))
    progress = _Pass.load(previous)
    if progress and source == "questions" and any(lane.skip >= _QUESTION_WINDOW for lane in progress.lanes):
        progress = None
    if progress is None:
        start = int(_when(now).timestamp())
        finished = _finished(previous)
        full = finished["full"] if finished else None
        since = None
        if finished and 0 <= start - full < _FULL_EVERY and start >= finished["water"]:
            since = max(0, finished["water"] - _RECENT_OVERLAP)
        progress = _Pass(start=start, full=full, since=since)
        cursor = progress.dump()
        _write(session, identity, previous, cursor=cursor, status="running")
        previous = cursor
    _commit(session)
    seen = set()
    changed = False
    visited = set()
    for _ in range(page_budget):
        stamp = _when(now)
        slot = _next_slot(progress, visited, int(stamp.timestamp()))
        if slot is None:
            # At most one read of each fresh head per call. History may consume extra budget.
            visited.difference_update({2, 3})
            slot = _next_slot(progress, visited, int(stamp.timestamp()))
        if slot is None:
            break
        visited.add(slot)
        answered = bool(slot % 2)
        lane = progress.lanes[int(answered)]
        skip, end = (0, None) if slot < 2 else (lane.skip, lane.end)
        since = None if slot < 2 or lane.offset_only else progress.since
        take = min(page_size, _QUESTION_WINDOW - skip) if source == "questions" else page_size
        progress.turn = (slot + 1) % 4
        try:
            rows = await fetch_page(answered=answered, take=take, skip=skip, date_from=since, date_to=end)
            ids = _identifiers(rows, take)
        except Exception as exc:
            error = _error_code(exc)
        else:
            error = None
            try:
                if not _write(session, identity, previous, status="running"):
                    session.rollback()
                    return {source: len(seen), "changed": changed, "skipped": "concurrent", "partial": True}
                page_changed = bool(apply_page(session, rows, answered))
                session.flush()
            except Exception:
                session.rollback()
                error = "local"

        stamp = _when(now)
        if error:
            progress.errors[str(slot)] = error
        else:
            progress.errors.pop(str(slot), None)
            if slot >= 2 or lane.phase == "new":
                _advance(lane, rows, ids, take, source, int(stamp.timestamp()),
                         progress.since if slot < 2 else since, slot < 2)
            progress.pages += 1
            progress.last = [int(stamp.timestamp() * 1000), len(ids), page_changed]
            seen.update(ids)
            changed |= page_changed
        status, message = _status(progress)
        if status == "success":
            # Use start, not completion, as the inclusive watermark. New rows can arrive
            # throughout a multi-day pass; the next interval covers them after any pause.
            full = int(stamp.timestamp()) if progress.since is None else progress.full
            mode = "full" if progress.since is None else "incremental"
            cursor = json.dumps(dict(v=1, done=True, water=progress.start, full=full, mode=mode),
                                separators=(",", ":"))
        else:
            cursor = progress.dump()
        values = dict(cursor=cursor, last_sync_at=stamp, status=status, last_error=message,
                      last_changed=changed, last_result_count=len(seen))
        if not error and page_changed:
            values["last_change_at"] = stamp
        if status == "success":
            values["last_success_at"] = stamp
        if not _write(session, identity, previous, **values):
            session.rollback()
            return {source: len(seen), "changed": changed, "skipped": "concurrent", "partial": True}
        _commit(session)
        previous = cursor
        if error or status == "success":
            break

    result = {source: len(seen), "changed": changed}
    status, message = _status(progress)
    if status != "success":
        result["partial"] = True
    if status == "error":
        result["error"] = message
    return result
