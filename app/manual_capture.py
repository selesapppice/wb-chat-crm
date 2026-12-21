"""Single process guard for the manual, laptop-only Seller diagnostic tools."""
from pathlib import Path

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from .config import Settings
from .finance_sales_schedule import writes_disabled


# The probes historically open this specific local database. A test configuration
# must never fall back to it, including when a tool is run with --apply.
PILOT_DB = Path("D:/WB_CRM/Data/crm_chats.db")


def require_local_capture(settings: Settings, account_id: str | None = None) -> Path:
    if (settings.demo_mode or not settings.enable_internal_wb_capture
            or settings.public_origin or settings.host != "127.0.0.1"
            or not writes_disabled(settings)
            or (account_id is not None and account_id not in settings.active_account_ids)):
        raise ValueError("local_readonly_capture_required")
    try:
        url = make_url(settings.database_url)
    except ArgumentError as exc:
        raise ValueError("local_pilot_database_required") from exc
    # Compare lexically before any filesystem access. Do not resolve a foreign
    # path or open a remote share to determine whether it belongs to the pilot.
    if (url.drivername != "sqlite" or url.host or url.query or not url.database
            or Path(url.database) != PILOT_DB or not PILOT_DB.is_absolute()
            or not PILOT_DB.is_file()):
        raise ValueError("local_pilot_database_required")
    return PILOT_DB
