"""Calendar used for WB event dates in reports, trend charts and drill-downs."""
from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo


MOSCOW = ZoneInfo("Europe/Moscow")


def business_day(stamp: datetime | str | None) -> date | None:
    """SQLite drops UTC offsets. A naive string directly from WB only gives a local day."""
    try:
        if isinstance(stamp, str):
            value = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if value.tzinfo is None:
                return value.date()
        elif isinstance(stamp, datetime):
            value = stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
        else:
            return None
        return value.astimezone(MOSCOW).date()
    except (ValueError, OverflowError):
        return None


def in_period(day: date | None, start: date | None, end: date | None) -> bool:
    if day is None:
        return start is None and end is None
    return (start is None or day >= start) and (end is None or day <= end)
