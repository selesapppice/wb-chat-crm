"""Only fake event handles and synthetic XML. No access to the computer's event log."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app import local_sleep as sleep


NOW = datetime(2026, 12, 7, 10, tzinfo=timezone.utc)
START = "2026-12-06T03:00:00.1234567+03:00"
END = "2026-12-07T09:30:00.0000000Z"
PERIOD = (datetime(2026, 12, 6, 0, 0, 0, 123456, timezone.utc), NOW - timedelta(minutes=30))


def event(start=START, end=END):
    return (f'<Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event"><EventData>'
            f'<Data Name="SleepTime">{start}</Data><Data Name="WakeTime">{end}</Data>'
            '<Data Name="OtherData">Unused</Data></EventData></Event>')


def test_parser_accepts_utc_and_offsets_and_filters_by_wake_time():
    assert sleep._parse_period(event(), NOW) == PERIOD
    boundary = NOW - timedelta(days=2)
    since = boundary - timedelta(days=3)
    assert sleep._parse_period(event(since.isoformat(), boundary.isoformat()), NOW) == (since, boundary)
    for bad in ("<bad", "<Event/>", event("", END), event(START, "2026-12-07T09:00:00"),
                event(END, START), event(END, END), event(START, "2026-12-08T09:00:00Z"),
                event(since.isoformat(), (boundary - timedelta(seconds=1)).isoformat()),
                event().replace("OtherData", "SleepTime")):
        assert sleep._parse_period(bad, NOW) is None


class FakeLog:
    def __init__(self, pages):
        self.pages = pages
        self.closed = []
        self.calls = 0

    def EvtQuery(self, session, path, query, flags):
        assert session is None and path == "System" and flags == 0x201
        assert "Microsoft-Windows-Power-Troubleshooter" in query and "EventID=1 " in query
        assert "timediff(@SystemTime) <= 172800000" in query
        return 777

    def EvtNext(self, query, size, handle, timeout, flags, count):
        assert query == 777 and size == 1 and 0 < timeout <= 50 and flags == 0
        if self.calls == len(self.pages):
            return False
        self.calls += 1
        handle._obj.value = self.calls
        count._obj.value = 1
        return True

    def EvtRender(self, context, handle, flags, size, buffer, used, props):
        assert context is None and flags == 1 and size == sleep.ctypes.sizeof(buffer)
        text = self.pages[handle.value - 1]
        if text is None:
            return False
        buffer.value = text
        return True

    def EvtClose(self, handle):
        self.closed.append(getattr(handle, "value", handle))


def test_only_local_system_wakes_and_all_handles_closed(monkeypatch):
    log = FakeLog([event(), "<incomplete", event()])
    monkeypatch.setattr(sleep, "_api", lambda: log)
    monkeypatch.setattr(sleep.ctypes, "get_last_error", lambda: 259, raising=False)
    assert sleep._read_periods(NOW) == (PERIOD,)
    assert log.closed == [1, 2, 3, 777]
    log = FakeLog([event(), None])
    assert sleep._read_periods(NOW) == (PERIOD,)
    assert log.closed == [1, 2, 777]
    log = FakeLog([event()])
    monkeypatch.setattr(sleep.ctypes, "get_last_error", lambda: 1460, raising=False)
    assert sleep._read_periods(NOW) == (PERIOD,)
    assert log.closed == [1, 777]


def test_wake_query_has_fixed_limit(monkeypatch):
    log = FakeLog([event()] * 300)
    monkeypatch.setattr(sleep, "_api", lambda: log)
    monkeypatch.setattr(sleep, "time", SimpleNamespace(monotonic=lambda: 1))
    assert sleep._read_periods(NOW) == (PERIOD,)
    assert log.calls == 64 and len(log.closed) == 65 and log.closed[-1] == 777


@pytest.mark.parametrize("denied", [False, True])
def test_cached_success_or_denied_and_no_lookup_outside_windows(monkeypatch, denied):
    calls = []
    stamp = 0
    def read(now):
        calls.append(now)
        if denied:
            raise PermissionError()
        return ((now - timedelta(hours=2), now - timedelta(hours=1)),)
    monkeypatch.setattr(sleep, "_cache_until", 0)
    monkeypatch.setattr(sleep, "_periods", ())
    monkeypatch.setattr(sleep, "time", SimpleNamespace(monotonic=lambda: stamp))
    monkeypatch.setattr(sleep, "_read_periods", read)
    monkeypatch.setattr(sleep, "sys", SimpleNamespace(platform="linux"))
    assert sleep.local_sleep_periods() == () and not calls
    monkeypatch.setattr(sleep, "sys", SimpleNamespace(platform="win32"))
    first = sleep.local_sleep_periods()
    assert bool(first) != denied and len(calls) == 1
    stamp += 179
    assert sleep.local_sleep_periods() == first and len(calls) == 1
    stamp += 2
    sleep.local_sleep_periods()
    assert len(calls) == 2
