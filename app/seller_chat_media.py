"""Merge verified Seller history into existing chat media; never create messages."""
from collections import defaultdict
import json
from uuid import UUID

from sqlalchemy import select

from .account_registry import expected_supplier_id
from .models import Account, Chat, Message
from .customer_media import message_attachments
from .services import _refresh_replayed_media, _known_datetime, _wb_timestamp


def shard_chat_id(value):
    # Only shard 1 has been observed and verified for this adapter.
    if not isinstance(value, str) or not value.startswith("1:"):
        raise ValueError("unsupported_chat_shard")
    raw = value[2:]
    if str(UUID(raw)) != raw:
        raise ValueError("invalid_chat_id")
    return raw


def _media(event):
    message = event.get("message")
    attachments = message.get("attachments") if isinstance(message, dict) else None
    if not isinstance(attachments, dict) or not isinstance(message.get("text"), str):
        return None
    copied = {}
    for kind, field in (("images", "imageUUID"), ("files", "fileUUID")):
        items = attachments.get(kind)
        if items is None:
            continue
        if not isinstance(items, list):
            return None
        copied[kind] = []
        for item in items:
            if not isinstance(item, dict):
                return None
            data = {k: item[k] for k in ("url", "date", "name", "contentType", "size") if k in item}
            identifier = item.get(field)
            if identifier:
                try:
                    canonical = str(UUID(identifier))
                except (ValueError, TypeError, AttributeError):
                    return None
                if canonical != identifier:
                    return None
                # Verified against identical Seller and official-download bytes.
                data["downloadID"] = canonical
            copied[kind].append(data)
    return {"text": message["text"], "attachments": copied}


def save_seller_chat_media(db, account_id, supplier_id, chat_id, payload):
    """Caller verifies the live session SID before request and commit; owns transaction."""
    account = db.get(Account, account_id)
    if not account or not account.enabled or not supplier_id or expected_supplier_id(db, account_id) != supplier_id:
        raise ValueError("seller_media_account_mismatch")
    internal = shard_chat_id(chat_id)
    chat = db.scalar(select(Chat).where(Chat.account_id == account_id, Chat.wb_chat_id == chat_id,
                                       Chat.is_demo.is_(False)))
    if chat is None:
        raise ValueError("seller_media_chat_unknown")
    events = payload.get("events") if isinstance(payload, dict) else None
    if not isinstance(events, list) or len(events) > 50 or payload.get("error") or payload.get("errors"):
        raise ValueError("seller_media_invalid_history")
    if any(not isinstance(e, dict) or e.get("chatID") != internal for e in events):
        raise ValueError("seller_media_history_scope_mismatch")
    rows = db.scalars(select(Message).where(Message.account_id == account_id, Message.chat_id == chat.id)).all()
    by_id = {row.wb_event_id: row for row in rows}
    replays = defaultdict(list)
    for event in events:
        eid = event.get("eventID")
        sender = event.get("sender")
        if not isinstance(eid, str) or not eid or not isinstance(sender, dict):
            continue
        candidates = [key for key in (eid, "1:" + eid) if key in by_id]
        if len(candidates) != 1 or sender.get("type") not in ("client", "seller"):
            continue
        try:
            saved = json.loads(by_id[candidates[0]].raw_json or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(saved, dict) or _known_datetime(_wb_timestamp(
                saved, "addTime", "eventDate", "createdAt", "date", "timestamp")) is None:
            continue
        stamp = event.get("addTime")
        if type(stamp) not in (int, float) or stamp <= 0 or event.get("eventType", "message") != "message":
            continue
        message = _media(event)
        if message is None or event["message"].get("actionType", "create") != "create":
            continue
        replay = {"chatID": chat_id, "eventID": candidates[0], "eventType": "message",
                  "sender": "buyer" if sender["type"] == "client" else "seller", "addTime": stamp,
                  "message": message}
        replays[candidates[0]].append((chat_id, replay))
    before = sum(bool(a.original or a.download_id) for row in rows for a in message_attachments(row))
    changed = _refresh_replayed_media(db, account_id, replays, {chat_id: chat})
    after = sum(bool(a.original or a.download_id) for row in rows for a in message_attachments(row))
    return {"matched_events": len(replays), "changed_chats": len(changed), "recovered_attachments": after - before}
