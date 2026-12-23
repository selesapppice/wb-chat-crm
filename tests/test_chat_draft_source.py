from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest

from app.draft_source import _chat


BUYER_TEXT = "Какой объём у кружки?"


def draft_for_event(event):
    message = SimpleNamespace(sender="buyer", wb_event_id="msg", text=BUYER_TEXT,
                              occurred_at=datetime.now(timezone.utc), raw_json=json.dumps(event))
    row = SimpleNamespace(is_demo=False, account_id="shop", id=1, wb_chat_id="chat",
                          article="123", product="Кружка", seller_article="MUG-01")
    return _chat(SimpleNamespace(scalar=lambda query: message), row)


EVENT = {"eventType": "message", "sender": "client", "chatID": "chat",
         "eventID": "msg", "message": {"text": BUYER_TEXT}}


@pytest.mark.parametrize("change", [
    {"sender": None}, {"sender": "unknown"}, {"senderType": "seller"},
    {"eventType": "other"}, {"chatID": "other"}, {"eventID": "other"},
    {"message": "different"}, {"sender": "seller"},
])
def test_draft_requires_exact_buyer_event(change):
    with pytest.raises(ValueError, match="invalid_record"):
        draft_for_event({**EVENT, **change})


def test_valid_chat_draft_uses_only_confirmed_buyer_text():
    assert draft_for_event(EVENT)["текст"] == BUYER_TEXT
