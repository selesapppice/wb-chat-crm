"""Кэш тяжёлых расчётов: пересчёт только если изменились данные кабинета (или истёк TTL)."""
import contextvars
import logging
import threading
import time
from collections import Counter, OrderedDict

from sqlalchemy import event
from sqlalchemy.orm import Session

from .account_registry import analytics_account_ids, viewer_accounts
from .case_services import account_data_revision

# Explicit report refreshes wait for a current revision, still sharing fresh results.
manual_report = contextvars.ContextVar("manual_report", default=False)
TTL_SECONDS = 120
MAX_ENTRIES = 256
# Heavy analytics: show the previous result at once and recompute in the
# background, if it is not older than this. 0 disables (tests use 0).
STALE_SECONDS = 600

logger = logging.getLogger(__name__)
_lock = threading.Lock()
_entries: OrderedDict = OrderedDict()
_key_locks: dict = {}
_refreshing: set = set()
_writes: Counter = Counter()


@event.listens_for(Session, "after_flush")
def _count_writes(session, _context):
    """Every ORM write in this process, per table and cabinet, including fields without timestamps."""
    touched = [(getattr(obj, "__tablename__", None), getattr(obj, "account_id", None))
               for obj in (*session.new, *session.dirty, *session.deleted)]
    if touched:
        with _lock:
            _writes.update(key for key in touched if key[0] and key[1])


def write_generation(table: str, account_id: str) -> int:
    with _lock:
        return _writes[table, account_id]


_ttl_entries: dict = {}


def clear_ttl() -> None:
    with _lock:
        _ttl_entries.clear()


def ttl_cached(db, key, ttl: float, compute):
    """Короткий кэш без проверки ревизии — для частых опросов. Любая запись (не GET) его сбрасывает."""
    full_key = (str(db.get_bind().url), key)
    now = time.monotonic()
    with _lock:
        hit = _ttl_entries.get(full_key)
        if hit and now - hit[0] <= ttl:
            return hit[1]
    value = compute()
    with _lock:
        _ttl_entries[full_key] = (now, value)
    return value


def clear() -> None:
    with _lock:
        _entries.clear()
        _key_locks.clear()
        _ttl_entries.clear()


def revision(db, account_ids) -> str:
    return "#".join(f"{key}:{account_data_revision(db, key)}" for key in sorted(account_ids))


def cached_endpoint(name: str, stale: bool = False, *, seed_ids=None):
    """Для синхронных эндпоинтов с аргументами db и account_id; ключ — все остальные аргументы.

    stale=True: при изменившихся данных сразу отдаётся прошлый результат (не старше
    STALE_SECONDS), а новый считается в фоне в отдельной сессии той же базы."""
    import functools
    import inspect

    def decorate(function):
        signature = inspect.signature(function)

        @functools.wraps(function)
        def wrapper(*args, **kwargs):
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            values = bound.arguments
            db = values["db"]
            own_read = not db.in_transaction()
            try:
                ids = analytics_account_ids(db, values.get("account_id", "all"), seed_ids)
                current = revision(db, ids)
            finally:
                # The producer may need a connection after taking the key lock.
                # Never queue consumers there while holding their metadata reads.
                if own_read:
                    db.rollback()
            params = repr(sorted((key, repr(value)) for key, value in values.items() if key != "db")) + "|" + ",".join(sorted(ids))
            refresh = None
            if stale and not manual_report.get():
                bind = db.get_bind()

                def refresh():
                    with Session(bind=bind, autoflush=False, expire_on_commit=False) as fresh:
                        return function(**{**values, "db": fresh})
            return get_or_compute(db, (name, params, viewer_accounts.get()), ids,
                                  lambda: function(*args, **kwargs), current=current, refresh=refresh)
        return wrapper
    return decorate


def _store(full_key, started, current, value):
    # A full archive scan can take longer than the response TTL. Keep the
    # input revision check, but start its reuse window once a result exists.
    key = full_key[1]
    if isinstance(key, tuple) and key and key[0] in (
        "report_summary", "analytics_products", "workspace_analytics", "workspace_overview"
    ):
        started = time.monotonic()
    with _lock:
        _entries[full_key] = (started, current, value)
        _entries.move_to_end(full_key)
        while len(_entries) > MAX_ENTRIES:
            old, _ = _entries.popitem(last=False)
            _key_locks.pop(old, None)


def _background(full_key, key_lock, current, refresh, context):
    try:
        with key_lock:
            started = time.monotonic()
            # The caller's context carries the employee's cabinet set (viewer_accounts).
            value = context.run(refresh)
        _store(full_key, started, current, value)
    except Exception:
        logger.warning("Фоновый пересчёт аналитики не удался; при следующем открытии посчитаем заново")
    finally:
        with _lock:
            _refreshing.discard(full_key)


def get_or_compute(db, key, account_ids, compute, ttl: int = TTL_SECONDS, current: str | None = None,
                   refresh=None):
    """Одинаковые параллельные запросы ждут один расчёт, а не считают каждый своё.

    current — своя ревизия входных данных, если расчёт зависит не от всего кабинета.
    refresh — расчёт в отдельной сессии: с ним устаревший результат отдаётся сразу."""
    full_key = (str(db.get_bind().url), key)
    current = revision(db, account_ids) if current is None else current
    with _lock:
        key_lock = _key_locks.setdefault(full_key, threading.Lock())
        hit = _entries.get(full_key)
        now = time.monotonic()
        if refresh is not None and STALE_SECONDS and hit and now - hit[0] <= STALE_SECONDS \
                and not (hit[1] == current and now - hit[0] <= ttl):
            if full_key not in _refreshing and len(_refreshing) < 2:
                _refreshing.add(full_key)
                threading.Thread(target=_background, daemon=True, name="analytics-refresh",
                                 args=(full_key, key_lock, current, refresh, contextvars.copy_context())).start()
            _entries.move_to_end(full_key)
            return hit[2]
    with key_lock:
        now = time.monotonic()
        with _lock:
            hit = _entries.get(full_key)
            if hit and hit[1] == current and now - hit[0] <= ttl:
                _entries.move_to_end(full_key)
                return hit[2]
        value = compute()
        _store(full_key, now, current, value)
        return value
