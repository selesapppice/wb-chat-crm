"""Recover order evidence from the structured WB opening message, never from buyer text."""
from __future__ import annotations

import json
from collections import defaultdict
from math import isfinite

from sqlalchemy import literal_column, or_, select

from .models import Chat, LocalDataMigration, Message, OrderSnapshot
from .return_links import CHAT_RID_SQL, RID, identifiers

ORIGIN = "_crm_opening_card"


def migration_name(account_id):
    return f"wb-opening-card-v1:{account_id}"


def _obj(value):
    return value if isinstance(value, dict) else {}


def _read(raw):
    try:
        return _obj(json.loads(raw))
    except (ValueError, TypeError, RecursionError):
        return {}


def opening_card(event, chat_id, event_id):
    if (event.get("eventType") != "message" or event.get("isNewChat") is not True
            or not event_id or not chat_id or event.get("eventID") != event_id
            or event.get("chatID") != chat_id or _obj(event.get("chat")).get("chatID", chat_id) != chat_id):
        return None
    attachments = _obj(_obj(event.get("message")).get("attachments"))
    good = _obj(attachments.get("goodCard"))
    rid, nm = good.get("rid"), good.get("nmID")
    if (not isinstance(rid, str) or not rid.strip() or rid.strip() != rid or len(rid) > 180
            or type(nm) is not int or nm <= 0 or identifiers(good, RID) != {rid}
            or identifiers(good, ("nmID", "nmId", "nm_id")) != {str(nm)}):
        return None
    card = {"rid": rid, "nmID": nm}
    for key, limit in (("name", 300), ("size", 80)):
        value = good.get(key)
        if isinstance(value, str) and value.strip():
            card[key] = value.strip()[:limit]
    price, code = good.get("price"), good.get("priceCurrency")
    if type(price) in (int, float) and 0 <= price < 1e16 and isfinite(price):
        card["price"] = price
        if isinstance(code, str) and len(code.strip()) == 3 and code.strip().isascii() and code.strip().isalnum():
            card["priceCurrency"] = code.strip().upper()
    return card


MEDIA_REVISION = "_crm_media_revision"


def media_revision(chat):
    value = _read(chat.raw_json).get(MEDIA_REVISION)
    return value if type(value) is int and 0 < value < 2**53 else 0


def mark_media_changed(chat):
    raw = _read(chat.raw_json)
    raw[MEDIA_REVISION] = media_revision(chat) + 1
    chat.raw_json = json.dumps(raw, ensure_ascii=False)


def retain_opening_card(chat, incoming):
    # Only the CRM can advance this counter. A WB snapshot can omit attachments.
    revision = media_revision(chat)
    if revision or MEDIA_REVISION in incoming:
        incoming = dict(incoming)
        incoming.pop(MEDIA_REVISION, None)
        if revision:
            incoming[MEDIA_REVISION] = revision
    # A sparse list response must not erase an order recovered from the archive.
    if any(incoming.get(k) for k in ("goodCard", "good", "product")):
        return incoming
    old = _read(chat.raw_json)
    good = _obj(old.get("goodCard"))
    if old.get(ORIGIN) and good and chat.article == str(good.get("nmID")):
        return {**incoming, "goodCard": good, ORIGIN: True}
    return incoming


def project_cards(session, account_id, chats, events):
    """Only use unique, corroborated chat/order pairs within the current cabinet."""
    candidates = defaultdict(dict)
    owners = defaultdict(set)
    for cid, event_id, event in events:
        chat = chats.get(cid)
        if not chat or chat.is_demo or chat.account_id != account_id:
            continue
        card = opening_card(event, chat.wb_chat_id, event_id)
        if card:
            owners[card["rid"]].add(cid)
            candidates[cid][card["rid"], card["nmID"]] = card
    if not candidates:
        return []
    # Look up existing links in bulk. Never take an order from another chat.
    bound = defaultdict(set)
    sku = {}
    rids = list(owners)
    query = select(OrderSnapshot.rid, OrderSnapshot.chat_id, OrderSnapshot.nm_id).where(
        OrderSnapshot.account_id == account_id)
    if len(rids) + len(candidates) < 800:
        query = query.where(or_(OrderSnapshot.rid.in_(rids), OrderSnapshot.chat_id.in_(list(candidates))))
    for rid, cid, nm in session.execute(query):
        if cid is not None:
            owners[rid].add(cid)
            bound[cid].add(rid)
        sku[rid] = nm
    rid_column = literal_column(CHAT_RID_SQL)
    for start in range(0, len(rids), 400):
        for cid, rid in session.execute(select(Chat.id, rid_column).where(
                Chat.account_id == account_id, Chat.is_demo.is_(False),
                rid_column.in_(rids[start:start + 400]))):
            owners[rid].add(cid)
    changed = []
    for cid, cards in candidates.items():
        chat = chats[cid]
        raw = _read(chat.raw_json)
        if len(cards) != 1 or any(raw.get(k) for k in ("goodCard", "good", "product")):
            continue
        (rid, nm), card = next(iter(cards.items()))
        if (owners[rid] != {cid} or bound[cid] - {rid} or sku.get(rid) not in (None, "", str(nm))
                or chat.article not in (None, "", str(nm)) or raw.get("chatID", chat.wb_chat_id) != chat.wb_chat_id):
            continue
        chat.raw_json = json.dumps({**raw, "goodCard": card, ORIGIN: True}, ensure_ascii=False)
        chat.article = str(nm)
        chat.product = chat.product or card.get("name")
        changed.append(chat)
    return changed


def backfill_chat_cards(session, account_id):
    from .case_services import cache_order_batch

    marker = migration_name(account_id)
    if session.get(LocalDataMigration, marker):
        return 0
    rows = session.execute(select(Message.chat_id, Message.wb_event_id, Message.raw_json)
                           .join(Chat, Chat.id == Message.chat_id)
                           .where(Chat.account_id == account_id, Message.account_id == account_id,
                                  Chat.is_demo.is_(False), Message.raw_json.contains('"goodCard"'))
                           .order_by(Message.id))
    chats = {c.id: c for c in session.scalars(select(Chat).where(
        Chat.account_id == account_id, Chat.is_demo.is_(False)))}
    changed = project_cards(session, account_id, chats, (
        (cid, event_id, _read(raw)) for cid, event_id, raw in rows))
    if changed:
        cache_order_batch(session, account_id, changed)
    session.add(LocalDataMigration(name=marker))
    session.flush()
    return len(changed)
