"""No live credentials or external calls. Regression tests for draft and directory input."""
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.cabinet_catalog import cabinet_directory
from app.config import Settings
from app.database import Base
from app.draft_source import _chat
from app.models import Account
from app.services import ensure_accounts


def draft(event):
    message = SimpleNamespace(sender="buyer", wb_event_id="msg", text="test",
                              occurred_at=datetime.now(timezone.utc), raw_json=json.dumps(event))
    row = SimpleNamespace(is_demo=False, account_id="test", id=1, wb_chat_id="chat",
                          article="123", product="test", seller_article="product")
    return _chat(SimpleNamespace(scalar=lambda query: message), row)


EVENT = {"eventType": "message", "sender": "client", "chatID": "chat",
         "eventID": "msg", "message": {"text": "test"}}


@pytest.mark.parametrize("change", [
    {"sender": None}, {"sender": "unknown"}, {"senderType": "seller"},
    {"eventType": "other"}, {"chatID": "other"}, {"eventID": "other"},
    {"message": "different"}, {"sender": "seller"},
])
def test_draft_requires_exact_buyer_event(change):
    with pytest.raises(ValueError, match="invalid_record"):
        draft({**EVENT, **change})


def test_valid_chat_draft_uses_only_confirmed_buyer_text():
    assert draft(EVENT)["текст"] == "test"


def test_directory_uses_local_settings_and_preserves_existing_names():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    cfg = Settings(_env_file=None, app_mode="demo", active_accounts="pobeda", cabinet_directory={})
    with Session(engine) as db:
        ensure_accounts(db, cfg)
        db.flush()
        db.get(Account, "pobeda").name = "Тестовый кабинет"
        ensure_accounts(db, cfg)
        assert cabinet_directory(db, {}) == [("pobeda", "Тестовый кабинет")]
        assert cabinet_directory(db, {"extra": "Пример"}) == [("extra", "Пример")]
        assert db.get(Account, "extra") is None
    engine.dispose()
