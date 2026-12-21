"""Validate WB seller identity for selected methods with a shared seller-info quota."""
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import time
from uuid import UUID

import httpx
from .wb_rate_limits import WBQuotaWait, wb_token_tier, acquire_wb_slot, defer_wb_slot, wb_retry_seconds
from .wb_token_identity import TokenIdentityError, declared_seller_id

SELLER_INFO = "https://common-api.wildberries.ru/api/v1/seller-info"
ANALYTICS = "https://seller-analytics-api.wildberries.ru"


CHAT_API = "https://buyer-chat-api.wildberries.ru"
FEEDBACK_API = "https://feedbacks-api.wildberries.ru"
RETURNS_API = "https://returns-api.wildberries.ru"


def _proof_path(account_id, token, settings, *, case=False):
    """Only on-disk databases have a persistent seller-info quota and proof."""
    url = getattr(settings, "database_url", "")
    if (getattr(settings, "demo_mode", True) or not url.startswith("sqlite:///" if case else "sqlite:////")
            or wb_token_tier(token) not in ("personal", "service")):
        return None
    try:
        canonical = "wb_" + UUID(declared_seller_id(token)).hex
        if account_id != canonical:
            if not case:
                return None
            from .account_registry import LEGACY_ACCOUNT_IDS
            if account_id not in LEGACY_ACCOUNT_IDS:
                return None
        path = Path(url[len("sqlite:///"):])
        return path if path.is_absolute() and path.is_file() else None
    except (ValueError, OSError):
        return None


def _cached_seller(account_id, token, settings, *, case=False):
    path = _proof_path(account_id, token, settings, case=case)
    if not path:
        return False
    try:
        now = int(time.time())
        with closing(sqlite3.connect(path.as_uri() + ".wb-limits?mode=ro", uri=True, timeout=0 if case else 1)) as con:
            return con.execute(
                "SELECT 1 FROM verified_report_access WHERE account=? AND digest=? AND verified_at BETWEEN ? AND ?",
                (account_id, hashlib.sha256(token.encode()).hexdigest(), now - 86400, now),
            ).fetchone() is not None
    except (ValueError, OSError, sqlite3.Error):
        return False


def cached_communication_seller(account_id, token, settings):
    """Reuse the seller-info proof, never the unverified JWT alone, for list GETs."""
    if getattr(settings, "wb_feedbacks_api_base_url", "").rstrip("/") != FEEDBACK_API:
        return False
    # List GETs and replies share a slot. A long reservation for every refresh would starve writes.
    case = _case_enabled(settings, "review") or _case_enabled(settings, "question")
    return _cached_seller(account_id, token, settings, case=case)


def _case_enabled(settings, kind):
    if kind == "return":
        return (getattr(settings, "allow_return_actions", False)
                and getattr(settings, "wb_returns_api_base_url", "").rstrip("/") == RETURNS_API)
    return (kind in ("review", "question") and getattr(settings, f"allow_{kind}_answers", False)
            and getattr(settings, "wb_feedbacks_api_base_url", "").rstrip("/") == FEEDBACK_API)


def cached_case_seller(account_id, token, settings, kind):
    """Quota evidence only. Callers must also recheck permissions and the independent profile binding."""
    return _case_enabled(settings, kind) and _cached_seller(account_id, token, settings, case=True)


def case_access_reason(token: str) -> str:
    """Explain a refused operation without exposing seller identifiers or credentials."""
    if wb_token_tier(token) not in ("personal", "service"):
        return "Для отправки нужен персональный или сервисный токен WB с правом записи."
    return ("CRM не подтвердила продавца для текущего токена. "
            "Дождитесь фоновой проверки WB или проверьте привязку кабинета.")


async def refresh_case_seller(db, settings, account_id, token):
    """Refresh seller-info in the case worker. Never fetch it from the UI or a write transaction."""
    from .account_registry import is_enabled_account, paired_supplier_id
    from .cabinet_write_policy import allowed
    from .wb_token_identity import require_feedback_write_access, require_return_write_access

    kinds = [k for k in ("review", "question", "return") if _case_enabled(settings, k)]
    if not kinds or not token or not _proof_path(account_id, token, settings, case=True):
        return False
    if not is_enabled_account(db, account_id, settings.active_account_ids):
        return False
    for kind in kinds:
        if not allowed(db, settings, account_id, kind):
            continue
        try:
            check = require_return_write_access if kind == "return" else require_feedback_write_access
            check(token, paired_supplier_id(db, account_id))
        except TokenIdentityError:
            continue
        db.rollback()  # The worker has committed its local changes before this read-only check.
        try:
            return await _verified_seller(token, account_id, settings, case=True)
        except (httpx.HTTPError, ValueError, OSError, sqlite3.Error, WBQuotaWait):
            return False
    return False


async def verified_for_reports(token, key, settings):
    if settings.wb_analytics_api_base_url.rstrip("/") != ANALYTICS:
        return False
    return await _verified_seller(token, key, settings)


async def verified_for_chat_reads(token, key, settings):
    """Only for the seller's chat list and event stream. No permission to send."""
    return await verified_chat_seller(token, key, settings)


async def verified_chat_seller(token, key, settings):
    """Confirm seller identity for chat pacing only. Write permissions are separate."""
    if settings.wb_chat_api_base_url.rstrip("/") != CHAT_API:
        return False
    try:
        return await _verified_seller(token, key, settings)
    except (httpx.HTTPError, ValueError, OSError, sqlite3.Error, WBQuotaWait):
        # A failed identity refresh cannot upgrade an unverified token's quota.
        return False


async def _verified_seller(token, key, settings, *, case=False):
    """Cache only WB's confirmation of the exact signed token and registered seller."""
    path = _proof_path(key, token, settings, case=case)
    if not path:
        return False
    sid = declared_seller_id(token)
    fingerprint = hashlib.sha256(token.encode()).hexdigest()
    with closing(sqlite3.connect(str(path)+".wb-limits")) as con:
        con.execute("CREATE TABLE IF NOT EXISTS verified_report_access "
                    "(account TEXT PRIMARY KEY, digest TEXT NOT NULL, verified_at INTEGER NOT NULL)")
        now = int(time.time())
        if con.execute("SELECT 1 FROM verified_report_access WHERE account=? AND digest=? AND verified_at BETWEEN ? AND ?",
                       (key, fingerprint, now - 86400, now)).fetchone():
            return True
    await acquire_wb_slot(token, "seller_info", 86400.1)
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=16) as client:
        response = await client.get(SELLER_INFO, headers={"Authorization": token})
    if response.status_code == 429:
        defer_wb_slot(token, "seller_info", wb_retry_seconds(response.headers, 86400))
    if response.status_code != 200:
        return False
    result = response.json()
    if (not isinstance(result, dict) or result.get("error", False) is not False
            or str(result.get("sid") or "").lower() != sid):
        return False
    with closing(sqlite3.connect(str(path)+".wb-limits")) as con, con:
        con.execute("INSERT OR REPLACE INTO verified_report_access VALUES (?,?,?)", (key, fingerprint, int(time.time())))
    return True
