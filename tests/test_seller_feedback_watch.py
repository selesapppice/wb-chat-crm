"""Local F/G scheduling, without opening AdsPower or contacting WB."""

from types import SimpleNamespace
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.database import Base
from app.models import Account, ProductSnapshot, SellerFeedbackSnapshot
from tools import watch_seller_feedback_fg as watch


def test_single_instance_lock_is_released(tmp_path):
    path = tmp_path / "fg.lock"
    with watch.single_instance(path):
        with pytest.raises(watch.AlreadyRunning):
            with watch.single_instance(path):
                pass
    with watch.single_instance(path):
        pass


def test_classification_requires_complete_article_batch():
    assert watch.classify_output(0, "entity_confirmed True\narticles 2\nfg_saved 123 10 9 pages 2\nfg_saved 456 3 3 pages 2") == (True, 2)
    assert watch.classify_output(0, "articles 2\nfg_saved 123 10 9 pages 2\nfeedback_error 456 False 429") == (False, 1)
    assert watch.classify_output(0, "profile_inactive") == (False, 0)
    assert watch.classify_output(1, "articles 0") == (False, 0)


def test_watch_skips_browser_when_all_results_are_fresh(monkeypatch):
    states = []
    monkeypatch.setattr(watch, "due_articles", lambda: [])
    monkeypatch.setattr(watch, "write_status", lambda **kwargs: states.append(kwargs))
    monkeypatch.setattr(watch.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("browser was started")))
    assert watch.run_once() is True
    assert states == [{"state": "fresh", "due": 0, "saved": 0}]


def test_watch_records_local_database_failure_without_starting_browser(monkeypatch):
    states = []
    monkeypatch.setattr(watch, "due_articles", lambda: (_ for _ in ()).throw(RuntimeError("db unavailable")))
    monkeypatch.setattr(watch, "write_status", lambda **kwargs: states.append(kwargs))
    monkeypatch.setattr(watch.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("browser was started")))
    assert watch.run_once() is False
    assert states == [{"state": "error", "due": 0, "saved": 0}]


def test_watch_checks_database_after_child(monkeypatch):
    checks = iter([["123"], []])
    states = []
    monkeypatch.setattr(watch, "due_articles", lambda: next(checks))
    monkeypatch.setattr(watch, "write_status", lambda **kwargs: states.append(kwargs))
    monkeypatch.setattr(watch.subprocess, "run", lambda command, **kwargs: SimpleNamespace(
        returncode=0, stdout="articles 1\nfg_saved 123 10 9 pages 2\n"))
    assert watch.run_once() is True
    assert states == [{"state": "success", "due": 1, "saved": 1}]


def test_due_scope_includes_products_without_saved_reviews(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    now = datetime(2026, 12, 5, 15, tzinfo=timezone.utc)
    with Session(engine) as db:
        db.add(Account(id="zhelezoglo", name="Железогло", token_env="Z", enabled=True))
        db.add(ProductSnapshot(account_id="zhelezoglo", nm_id="999"))
        db.add(SellerFeedbackSnapshot(account_id="zhelezoglo", nm_id="123", total_count=10,
                                      counted_count=9, pages=2, complete=True, observed_at=now))
        db.add(SellerFeedbackSnapshot(account_id="zhelezoglo", nm_id="456", total_count=5,
                                      counted_count=5, pages=2, complete=True,
                                      observed_at=now - timedelta(days=2)))
        db.commit()
    monkeypatch.setattr(watch, "SessionLocal", sessionmaker(bind=engine))
    assert watch.due_articles(now) == ["456", "999"]
    engine.dispose()
