"""Optional machine-local sleep evidence for the chat monitor. Never retain event XML."""
from __future__ import annotations

import ctypes
from ctypes import wintypes as win
from datetime import datetime, timedelta, timezone
import sys
import threading
import time
from xml.etree import ElementTree as ET


_LOOKBACK = timedelta(hours=48)
_QUERY = ("*[System[Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and EventID=1 "
          "and TimeCreated[timediff(@SystemTime) <= 172800000]]]")
_CHANNEL_REVERSE = 0x001 | 0x200
_RENDER_XML = 1
_NO_MORE_ITEMS = 259
_LIMIT = 64
_cache_lock = threading.Lock()
_cache_until = 0.0
_periods: tuple[tuple[datetime, datetime], ...] = ()


def _parse_period(xml: str, now: datetime) -> tuple[datetime, datetime] | None:
    try:
        fields = {}
        for node in ET.fromstring(xml).findall("./{*}EventData/{*}Data"):  # nosec B314 - XML comes from the local Windows event log API, not from the network
            name = node.get("Name")
            if name not in ("SleepTime", "WakeTime"):
                continue
            value = datetime.fromisoformat((node.text or "").strip().replace("Z", "+00:00"))
            if name in fields or value.tzinfo is None:
                return None
            fields[name] = value.astimezone(timezone.utc)
        start, end = fields["SleepTime"], fields["WakeTime"]
        if start < end and now - _LOOKBACK <= end <= now:
            return start, end
    except (ET.ParseError, ValueError, KeyError, OverflowError):
        pass
    return None


def _api():
    dll = ctypes.WinDLL("wevtapi", use_last_error=True)
    dll.EvtQuery.argtypes = [win.HANDLE, win.LPCWSTR, win.LPCWSTR, win.DWORD]
    dll.EvtQuery.restype = win.HANDLE
    ptr = ctypes.POINTER(win.DWORD)
    dll.EvtNext.argtypes = [win.HANDLE, win.DWORD, ctypes.POINTER(win.HANDLE), win.DWORD, win.DWORD, ptr]
    dll.EvtNext.restype = win.BOOL
    dll.EvtRender.argtypes = [win.HANDLE, win.HANDLE, win.DWORD, win.DWORD, win.LPVOID, ptr, ptr]
    dll.EvtRender.restype = win.BOOL
    dll.EvtClose.argtypes = [win.HANDLE]
    dll.EvtClose.restype = win.BOOL
    return dll


def _read_periods(now: datetime) -> tuple[tuple[datetime, datetime], ...]:
    api = _api()
    query = api.EvtQuery(None, "System", _QUERY, _CHANNEL_REVERSE)
    if not query:
        return ()
    try:
        periods = set()
        buffer = ctypes.create_unicode_buffer(32768)
        count, used, props = win.DWORD(), win.DWORD(), win.DWORD()
        deadline = time.monotonic() + 0.25
        for _ in range(_LIMIT):
            if time.monotonic() >= deadline:
                break
            event = win.HANDLE()
            if not api.EvtNext(query, 1, ctypes.byref(event), 50, 0, ctypes.byref(count)):
                # A timeout on an older entry cannot invalidate a wake we already observed.
                if ctypes.get_last_error() in (_NO_MORE_ITEMS, 1460, 258):
                    break
                return ()
            if not event.value:
                return ()
            try:
                if not api.EvtRender(None, event, _RENDER_XML, ctypes.sizeof(buffer), buffer,
                                     ctypes.byref(used), ctypes.byref(props)):
                    continue
                period = _parse_period(buffer.value, now)
                if period is not None:
                    periods.add(period)
            finally:
                api.EvtClose(event)
        return tuple(sorted(periods))
    finally:
        api.EvtClose(query)


def local_sleep_periods() -> tuple[tuple[datetime, datetime], ...]:
    """Wake events from the last 48 hours, in UTC. No evidence on unsupported hosts."""
    global _periods, _cache_until
    if sys.platform != "win32":
        return ()
    with _cache_lock:
        now = datetime.now(timezone.utc)
        if time.monotonic() >= _cache_until:
            try:
                _periods = _read_periods(now)
            except (OSError, AttributeError, ctypes.ArgumentError, ValueError, OverflowError):
                _periods = ()
            _cache_until = time.monotonic() + 180
        return tuple(pair for pair in _periods if now - _LOOKBACK <= pair[1] <= now)
