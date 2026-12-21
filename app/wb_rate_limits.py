"""A paced per-seller quota shared by CRM readers, manual refreshes and retries."""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import math
import re
import sqlite3
import threading
import time
from contextlib import closing
from datetime import timezone
from email.utils import parsedate_to_datetime
from uuid import UUID


# Persisted errors also contain retry durations and product IDs. Only explicit
# statuses (or legacy, standalone codes) may trigger a multi-hour backoff.
_HTTP_STATUS = re.compile(
    r"(?:\bWB\s+API\s+|\bHTTP(?:/\d(?:\.\d)?)?\s*:?\s*|^\s*)"
    r"([1-5][0-9]{2})\b(?!\s*(?:с\.|сек\b|seconds?\b))", re.IGNORECASE,
)


def wb_http_status(error: str | None) -> int | None:
    """A compound error must retain a real 429 across token changes."""
    if "WB ограничил частоту запросов (429)" in (error or ""):
        return 429  # Historic diagnostic from seller_product_schedule.
    statuses = [int(code) for code in _HTTP_STATUS.findall(error or "")]
    for code in (429, 401, 403):
        if code in statuses:
            return code
    return statuses[0] if statuses else None


class WBQuotaWait(RuntimeError):
    def __init__(self, seconds: float):
        self.seconds = max(1, math.ceil(seconds))
        super().__init__(f"Следующий запрос этого раздела доступен через {self.seconds} с.")


def _claims(token):
    try:
        parts = token.split(".")
        if len(parts) != 3 or len(parts[1]) > 22000:
            return {}
        raw = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        payload = json.loads(raw)
        return payload if isinstance(payload, dict) else {}
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return {}


def wb_token_tier(token: str) -> str:
    """Declared WB tier only; never verifies the signature or grants privileges."""
    return _declared_tier(_claims(token))


def _declared_tier(payload):
    acc, subject, testing = payload.get("acc"), payload.get("for"), payload.get("t")
    if type(acc) is not int:
        return "unknown"
    if acc == 1 and "for" not in payload and testing is False:
        return "basic"
    if acc == 2 and "for" not in payload and testing is True:
        return "test"
    if acc == 3 and subject == "self" and testing is False:
        return "personal"
    if acc == 4 and isinstance(subject, str) and subject.startswith("asid:") and subject[5:].strip() and testing is False:
        return "service"
    return "unknown"


def wb_quota_tier(token: str) -> str:
    """Independent verification is not wired. Claims inform display and restrictions,
    and never grant an elevated quota.
    """
    payload = _claims(token)
    if payload.get("t") is True or payload.get("acc") == 2:
        return "test"
    declared = _declared_tier(payload)
    return declared if declared == "basic" else "unknown"


# The previous release reserved the two methods independently. Consult their
# unexpired reservations on each return request, including after a restart.
_RETURN_GROUPS = ("returns", "returns:GET", "returns:PATCH")
_UPGRADE_INTERVALS = {
    "chat:chats": 3600.05, "chat:events": 3600.05, "chat:message": 3600.05,
    "chat:download": 360.05, "feedbacks_questions": 720.05,
    **{group: 3600.05 for group in _RETURN_GROUPS},
    "supplier_sales": 7200.05, "prices": 900.05, "order_feed": 10800.05,
}
_quota_path = None
_memory = {}
_lock = threading.Lock()


def configure_wb_quota(path):
    """Use a separate small SQLite file so reserving a request cannot block an active import."""
    global _quota_path
    if path:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS wb_slots (seller_key TEXT, group_name TEXT, "
                       "available_at REAL NOT NULL, PRIMARY KEY (seller_key, group_name))")
            if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                # The last request cannot be later than either the old deadline
                # or migration time. A longer existing 429 deadline still wins.
                now = time.time()
                db.executemany("UPDATE wb_slots SET available_at=MAX(available_at, MIN(?, available_at)+?) "
                               "WHERE group_name=?",
                               [(now, interval, group) for group, interval in _UPGRADE_INTERVALS.items()])
                db.execute("INSERT INTO wb_slots (seller_key, group_name, available_at) "
                           "SELECT seller_key, 'returns', MAX(available_at) FROM wb_slots "
                           "WHERE group_name IN ('returns:GET','returns:PATCH') GROUP BY seller_key "
                           "ON CONFLICT(seller_key, group_name) DO UPDATE "
                           "SET available_at=MAX(wb_slots.available_at, excluded.available_at)")
                db.execute("PRAGMA user_version=1")
    previous, _quota_path = _quota_path, path
    return previous


def _seller_key(token):
    try:
        value = str(UUID(str(_claims(token).get("sid"))))
    except ValueError:
        # Without seller identity a shared unknown bucket avoids one slot per token.
        value = "unknown"
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def _slot(key, group, interval, *, pause=False):
    groups = _RETURN_GROUPS if group in _RETURN_GROUPS else (group,)
    canonical = groups[0]
    if _quota_path is None:
        with _lock:
            now = time.time()
            previous = max(_memory.get((key, name), 0.0) for name in groups)
            if pause or previous <= now:
                _memory[key, canonical] = max(now + interval, previous)
                return 0
            return previous - now
    with closing(sqlite3.connect(_quota_path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        now = time.time()
        placeholders = ", ".join("?" for name in groups)
        row = db.execute(f"SELECT MAX(available_at) FROM wb_slots WHERE seller_key=? "
                         f"AND group_name IN ({placeholders})", (key, *groups)).fetchone()
        previous = row[0] or 0
        if not pause and previous > now:
            return previous - now
        db.execute("INSERT INTO wb_slots VALUES (?, ?, ?) ON CONFLICT(seller_key, group_name) "
                   "DO UPDATE SET available_at=excluded.available_at", (key, canonical, max(now + interval, previous)))
        return 0


async def acquire_wb_slot(token: str, group: str, interval: float):
    key = _seller_key(token)
    while True:
        wait = _slot(key, group, interval)
        if not wait:
            return
        if wait > 4:
            raise WBQuotaWait(wait)
        await asyncio.sleep(wait)


def defer_wb_slot(token: str, group: str, seconds: float):
    if math.isfinite(seconds) and seconds > 0:
        _slot(_seller_key(token), group, seconds, pause=True)


def wb_retry_seconds(headers, fallback: float):
    delay = fallback
    for name in ("Retry-After", "X-Ratelimit-Retry"):
        value = headers.get(name, "")
        try:
            seconds = float(value)
        except (ValueError, TypeError):
            if name != "Retry-After" or not value:
                continue
            try:
                stamp = parsedate_to_datetime(value)
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                seconds = stamp.timestamp() - time.time()
            except (TypeError, ValueError, OverflowError):
                continue
        if math.isfinite(seconds):
            delay = max(delay, seconds)
    return delay
