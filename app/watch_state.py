"""Какие кабинеты сейчас открыты у сотрудников. Только память процесса, в БД не пишется."""
import threading
import time

_lock = threading.Lock()
_watched: dict[str, float] = {}
_last_run: dict[tuple[str, str], float] = {}


def parse_watch(raw: str) -> list[str]:
    return [key for key in raw.split(",") if 0 < len(key) <= 100][:50]


def mark_watched(account_ids, now: float | None = None) -> None:
    stamp = time.monotonic() if now is None else now
    with _lock:
        for account_id in account_ids:
            _watched[account_id] = stamp


def is_hot(account_id: str, ttl: int, now: float | None = None) -> bool:
    current = time.monotonic() if now is None else now
    with _lock:
        seen = _watched.get(account_id)
    return seen is not None and current - seen <= ttl


def should_run(label: str, account_id: str, hot_ttl: int, cold_interval: int, now: float | None = None) -> bool:
    """Открытые кабинеты обновляются каждый цикл, остальные не чаще cold_interval."""
    current = time.monotonic() if now is None else now
    if is_hot(account_id, hot_ttl, current):
        return True
    with _lock:
        last = _last_run.get((label, account_id))
    return last is None or current - last >= cold_interval


def mark_run(label: str, account_id: str, now: float | None = None) -> None:
    with _lock:
        _last_run[(label, account_id)] = time.monotonic() if now is None else now


def continue_next_round(label: str, account_id: str) -> None:
    """Let one unfinished stream progress even when its tab is closed."""
    with _lock:
        _last_run.pop((label, account_id), None)


def reset() -> None:
    with _lock:
        _watched.clear()
        _last_run.clear()
