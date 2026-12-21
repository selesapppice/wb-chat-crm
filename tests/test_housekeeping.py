import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import database
from app import main as main_module
from app.models import Account, Base, SyncLog


def test_prune_sync_logs_keeps_recent(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 't.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    with factory() as db:
        db.add(Account(id="acc", name="acc", token_env="X"))
        db.flush()
        db.add_all([SyncLog(account_id="acc", started_at=datetime.now(timezone.utc) - timedelta(days=40)),
                    SyncLog(account_id="acc")])
        db.commit()
    assert database.prune_sync_logs(30) == 1
    with factory() as db:
        assert db.scalar(select(func.count(SyncLog.id))) == 1


def test_hung_cabinet_does_not_block_next(monkeypatch):
    monkeypatch.setattr(main_module, "SYNC_WATCHDOG_SECONDS", 0.05)
    monkeypatch.setattr(main_module, "_background_account_ids", lambda: ("a", "b"))
    monkeypatch.setattr(main_module, "account_token", lambda *_: "t")
    monkeypatch.setattr(main_module.watch_state, "should_run", lambda *a: True)
    seen = []

    async def worker(account_id):
        seen.append(account_id)
        if account_id == "a":
            await asyncio.sleep(1)
        return {"status": "ok"}

    asyncio.run(main_module._run_background_round(worker, "чатов"))
    assert sorted(seen) == ["a", "b"]


def test_background_round_runs_in_parallel_hot_first(monkeypatch):
    monkeypatch.setattr(main_module.settings, "sync_concurrency", 2)
    monkeypatch.setattr(main_module, "_background_account_ids", lambda: ("a", "b", "c", "d"))
    monkeypatch.setattr(main_module, "account_token", lambda *_: "t")
    monkeypatch.setattr(main_module.watch_state, "should_run", lambda *a: True)
    monkeypatch.setattr(main_module.watch_state, "is_hot", lambda key, ttl: key == "d")
    order, running, peak = [], [0], [0]

    async def worker(account_id):
        order.append(account_id)
        running[0] += 1
        peak[0] = max(peak[0], running[0])
        await asyncio.sleep(0.02)
        running[0] -= 1
        return {"status": "ok"}

    asyncio.run(main_module._run_background_round(worker, "чатов"))
    assert order[0] == "d" and peak[0] == 2 and len(order) == 4
