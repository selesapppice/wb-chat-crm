"""Bounded process-local samples. Never persist customer content or staff identifiers."""
from __future__ import annotations

from collections import OrderedDict
from datetime import timezone
from statistics import median
from threading import RLock
from weakref import WeakKeyDictionary


_lock = RLock()
_windows = WeakKeyDictionary()
LIMIT = 500


def _utc(t):
    return t.astimezone(timezone.utc) if t.tzinfo else t.replace(tzinfo=timezone.utc)


def record_committed(engine, account_id, events, committed_at, *, successful):
    """Start at the first complete pass. Old imports and guessed timestamps are not live samples."""
    now = _utc(committed_at)
    with _lock:
        accounts = _windows.setdefault(engine, {})
        if account_id not in accounts:
            if successful:
                accounts[account_id] = (now, OrderedDict())
            return
        since, samples = accounts[account_id]
        for mid, chat_id, occurred in events:
            source = _utc(occurred)
            if since <= source <= now and mid not in samples:
                samples[mid] = (chat_id, source, now)
                if len(samples) > LIMIT:
                    samples.popitem(last=False)


def delivery_stats(engine, account_id):
    with _lock:
        since, samples = _windows.get(engine, {}).get(account_id, (None, {}))
        times = [(saved - source).total_seconds() for _, source, saved in samples.values()]
    return {"since": since.isoformat() if since else None, "limit": LIMIT, "count": len(times),
            "median_seconds": median(times) if times else None, "max_seconds": max(times, default=None)}


def chat_samples(engine, account_id, chat_id, rows):
    with _lock:
        _, samples = _windows.get(engine, {}).get(account_id, (None, {}))
        result = {}
        for row in rows:
            sample = samples.get(row.id)
            if sample and sample[0] == chat_id and sample[1] == _utc(row.occurred_at) and row.sender == "buyer":
                result[row.id] = {"source_ms": int(sample[1].timestamp() * 1000),
                                  "saved_ms": int(sample[2].timestamp() * 1000)}
        return result
