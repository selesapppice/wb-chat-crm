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


def cached_communication_seller(account_id, token, settings):
    """Reuse the seller-info proof, never the unverified JWT alone, for list GETs."""
    if (getattr(settings, "demo_mode", True)
            or getattr(settings, "wb_feedbacks_api_base_url", "").rstrip("/") != FEEDBACK_API
            or not getattr(settings, "database_url", "").startswith("sqlite:////")
            or wb_token_tier(token) not in ("personal", "service")):
        return False
    try:
        if account_id != "wb_" + UUID(declared_seller_id(token)).hex:
            return False
        path = Path(settings.database_url[len("sqlite:///"):])
        if not path.is_file():
            return False
        now = int(time.time())
        with closing(sqlite3.connect(path.as_uri() + ".wb-limits?mode=ro", uri=True, timeout=1)) as con:
            return con.execute(
                "SELECT 1 FROM verified_report_access WHERE account=? AND digest=? AND verified_at BETWEEN ? AND ?",
                (account_id, hashlib.sha256(token.encode()).hexdigest(), now - 86400, now),
            ).fetchone() is not None
    except (ValueError, OSError, sqlite3.Error):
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


async def _verified_seller(token, key, settings):
    """Cache only WB's confirmation of the exact signed token and registered seller."""
    if (settings.demo_mode or not settings.database_url.startswith("sqlite:////") or
            wb_token_tier(token) not in ("personal", "service") or
            not token.split(".")[-1] or len(token.split(".")) != 3):
        return False
    try:
        sid = declared_seller_id(token)
    except TokenIdentityError:
        return False
    if key != "wb_" + UUID(sid).hex:
        return False
    path = Path(settings.database_url[len("sqlite:///"):])
    if not path.is_file():
        return False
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
    if not isinstance(result, dict) or str(result.get("sid") or "").lower() != sid:
        return False
    with closing(sqlite3.connect(str(path)+".wb-limits")) as con, con:
        con.execute("INSERT OR REPLACE INTO verified_report_access VALUES (?,?,?)", (key, fingerprint, int(time.time())))
    return True
