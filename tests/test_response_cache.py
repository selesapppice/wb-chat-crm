from types import SimpleNamespace

from app import response_cache


def fake_db():
    return SimpleNamespace(get_bind=lambda: SimpleNamespace(url="sqlite://test"))


def test_cache_reuses_result_until_revision_changes(monkeypatch):
    state = {"rev": "1", "calls": 0}
    monkeypatch.setattr(response_cache, "revision", lambda db, ids: state["rev"])

    def compute():
        state["calls"] += 1
        return {"n": state["calls"]}

    db = fake_db()
    first = response_cache.get_or_compute(db, "k", ["a"], compute)
    assert response_cache.get_or_compute(db, "k", ["a"], compute) is first
    assert state["calls"] == 1
    state["rev"] = "2"
    assert response_cache.get_or_compute(db, "k", ["a"], compute) == {"n": 2}
    assert response_cache.get_or_compute(db, "other", ["a"], compute) == {"n": 3}


def test_cache_expires_by_ttl(monkeypatch):
    monkeypatch.setattr(response_cache, "revision", lambda db, ids: "1")
    calls = []
    db = fake_db()
    response_cache.get_or_compute(db, "k", ["a"], lambda: calls.append(1) or 1, ttl=0)
    response_cache.get_or_compute(db, "k", ["a"], lambda: calls.append(1) or 1, ttl=0)
    assert len(calls) == 2


def test_stale_result_is_served_while_refreshing_in_background(monkeypatch):
    import threading
    monkeypatch.setattr(response_cache, "STALE_SECONDS", 600)
    state = {"rev": "1"}
    monkeypatch.setattr(response_cache, "revision", lambda db, ids: state["rev"])
    db = fake_db()
    release, refreshed = threading.Event(), []

    def slow_refresh():
        release.wait(5)
        refreshed.append(1)
        return "new"

    assert response_cache.get_or_compute(db, "k", ["a"], lambda: "old", refresh=slow_refresh) == "old"
    state["rev"] = "2"
    # Changed data: the previous numbers come back at once, one refresh starts.
    assert response_cache.get_or_compute(db, "k", ["a"], lambda: "sync", refresh=slow_refresh) == "old"
    assert response_cache.get_or_compute(db, "k", ["a"], lambda: "sync", refresh=slow_refresh) == "old"
    release.set()
    for _ in range(100):
        if ("sqlite://test", "k") not in response_cache._refreshing:
            break
        threading.Event().wait(0.02)
    assert refreshed == [1]
    assert response_cache.get_or_compute(db, "k", ["a"], lambda: "sync", refresh=slow_refresh) == "new"


def test_too_old_result_is_recomputed_synchronously(monkeypatch):
    import time
    monkeypatch.setattr(response_cache, "STALE_SECONDS", 0.05)
    state = {"rev": "1"}
    monkeypatch.setattr(response_cache, "revision", lambda db, ids: state["rev"])
    db = fake_db()
    response_cache.get_or_compute(db, "k", ["a"], lambda: "old", refresh=lambda: "bg")
    state["rev"] = "2"
    time.sleep(0.1)
    assert response_cache.get_or_compute(db, "k", ["a"], lambda: "sync", refresh=lambda: "bg") == "sync"
