"""Normalise WB chat events and check sender evidence for CRM workflows."""
from typing import Any


def _pick(data: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        value = data.get(key)
        if value not in (None, ""):
            return value
    return default


def _chat_id(data: dict[str, Any]) -> str:
    return str(_pick(data, "chatID", "chatId", "chat_id", "id", default=""))


def _event_text(event: dict[str, Any]) -> str:
    value = _pick(event, "message", "text", "body", default="")
    if isinstance(value, dict):
        value = _pick(value, "text", "message", default="")
    return str(value or "")


def _explicit_event_senders(event):
    # WB source identifies the client platform, not the author. Require an
    # explicit sender; preserve rejection of conflicting legacy role aliases.
    senders = {str(event[k]).strip().lower() for k in ("sender", "senderType")
               if event.get(k) not in (None, "")}
    source = str(event.get("source") or "").strip().lower()
    platforms = {"android", "ios", "rusite", "seller-portal", "seller-public-api"}
    if source and source not in platforms:
        senders.add(source)
    if not any(event.get(k) for k in ("sender", "senderType")):
        return set()
    return senders


def _confirmed_buyer_message(event: dict, wb_chat_id: str) -> bool:
    """Require explicit buyer evidence for reads, reports and draft preparation."""
    if not isinstance(event, dict):
        return False
    senders = _explicit_event_senders(event)
    if not senders or any(s not in {"buyer", "client", "customer"} for s in senders):
        return False
    if event.get("eventType") and str(event["eventType"]).lower() != "message":
        return False
    chat_ref = str(_pick(event, "chatID", "chatId", "chat_id", default=""))
    nested = event.get("chat")
    nested_ref = _chat_id(nested) if isinstance(nested, dict) else ""
    if {s for s in (chat_ref, nested_ref) if s} != {wb_chat_id}:
        return False
    if not _pick(event, "eventID", "eventId", "event_id", "id"):
        return False
    message = _pick(event, "message", "text", "body")
    content = _pick(message, "text", "message") if isinstance(message, dict) else message
    if isinstance(content, str) and content.strip():
        return True
    attachments = event.get("files") or event.get("attachments")
    if isinstance(message, dict):
        attachments = message.get("attachments") or message.get("files") or attachments
    if isinstance(attachments, dict):
        return any(attachments.get(k) for k in ("files", "images", "videos"))
    return isinstance(attachments, list) and bool(attachments)


def matches_buyer_text(event, chat_id: str, message) -> bool:
    if not _confirmed_buyer_message(event, chat_id):
        return False
    ids = {str(event[key]) for key in ("eventID", "eventId", "event_id", "id") if event.get(key)}
    return ids == {message.wb_event_id} and _event_text(event) == message.text
