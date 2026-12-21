"""Reconcile confirmed claim/order IDs in both directions within one cabinet."""
from __future__ import annotations

from collections import defaultdict

from sqlalchemy import literal_column, or_, select, tuple_

from .return_f12 import return_display_raw


RID = ("srID", "srid", "rid", "rId")
MARKET_ID = ("marketplaceOrderID", "marketplaceOrderId", "marketplace_order_id")
CONTAINERS = ("claim", "request", "details")


def _lookup_sql(names, prefixes=("", *(key + "." for key in CONTAINERS), "_crm_seller.fields.")):
    # These schema constants are used verbatim in both SQLite expression
    # indexes and SELECTs. All paths below are fixed field names.
    expressions = [
        f"NULLIF(TRIM(CAST(json_extract(raw_json, '$.{prefix}{key}') AS TEXT)), '')"
        for prefix in prefixes for key in names
    ]
    return "CASE WHEN json_valid(raw_json) THEN COALESCE(" + ", ".join(expressions) + ") END"


RAW_RID_SQL = _lookup_sql(RID)
MARKET_ID_SQL = _lookup_sql(MARKET_ID)
CHAT_RID_SQL = _lookup_sql(RID, ("goodCard.", "good.", "product."))
LOOKUP_INDEXES = {
    "return_snapshots": {
        "ix_return_account_raw_rid": RAW_RID_SQL,
        "ix_return_account_market_id": MARKET_ID_SQL,
    },
    "order_snapshots": {"ix_order_account_market_id": "order_id"},
    "chats": {"ix_chat_account_card_rid": CHAT_RID_SQL},
}


def identifiers(raw, names):
    containers = (raw, *(raw.get(key) for key in CONTAINERS))
    return {str(value).strip() for container in containers if isinstance(container, dict) for name in names
            if type(value := container.get(name)) in (str, int) and str(value).strip()}


def matches_article(article, other):
    return not article or not other or str(article) == str(other)


def order_chat_agrees(chat, order, rid, article=None, *, require_card_rid=False):
    from .case_services import _good_card

    if not rid or (order and (order.rid != rid or order.account_id != chat.account_id
                              or order.chat_id not in (None, chat.id))):
        return False
    good = _good_card(chat)
    declared_rids = identifiers(good, RID)
    articles = identifiers(good, ("nmID", "nmId", "nm_id"))
    articles.update(str(value) for value in (article, chat.article, order.nm_id if order else None) if value)
    valid_rid = declared_rids == {rid} if declared_rids or require_card_rid else True
    return valid_rid and len(articles) <= 1


def confirmed_return_chats(db, keys, orders=None):
    from .config import get_settings
    from .models import Chat, OrderSnapshot

    if not keys:
        return {}
    if orders is None:
        orders = {(o.account_id, o.rid): o for o in db.scalars(select(OrderSnapshot).where(
            tuple_(OrderSnapshot.account_id, OrderSnapshot.rid).in_(keys)))}
    live = [] if get_settings().demo_mode else [Chat.is_demo.is_(False)]
    bound, unbound = {}, defaultdict(set)
    for key in keys:
        order = orders.get(key)
        if order and order.chat_id:
            bound[key] = order.chat_id
        else:
            account, rid = key
            unbound[account].add(rid)
    known = {}
    if bound:
        rows = {chat.id: chat for chat in db.scalars(select(Chat).where(Chat.id.in_(set(bound.values())), *live))}
        for key, chat_id in bound.items():
            chat = rows.get(chat_id)
            if chat and order_chat_agrees(chat, orders[key], key[1]):
                known[key] = chat
    if unbound:
        field = literal_column(CHAT_RID_SQL)
        by_account = [(Chat.account_id == account) & field.in_(rids) for account, rids in unbound.items()]
        candidates = defaultdict(list)
        for chat, rid in db.execute(select(Chat, field).where(or_(*by_account), *live)):
            key = (chat.account_id, rid)
            if order_chat_agrees(chat, orders.get(key), rid, require_card_rid=True):
                candidates[key].append(chat)
        known.update({key: rows[0] for key, rows in candidates.items() if len(rows) == 1})
    return known


def resolved_claim_orders(db, claims):
    from .models import OrderSnapshot

    entries, rid_keys, market_keys = [], set(), set()
    for row in claims:
        raw = return_display_raw(row.raw_json, request_number=row.request_number, rid=row.rid)
        rids = identifiers(raw, RID)
        if row.rid:
            rids.add(row.rid)
        numbers = identifiers(raw, ("ID", "id", "claimId", "claimID", "claim_id", "requestNumber"))
        markets = identifiers(raw, MARKET_ID)
        valid = len(rids) <= 1 and len(markets) <= 1 and (not numbers or numbers == {row.request_number})
        rid = next(iter(rids), None) if valid else None
        market = next(iter(markets), None) if valid else None
        articles = identifiers(raw, ("nmID", "nmId", "nm_id"))
        if isinstance(product := raw.get("productDetails"), dict):
            articles.update(identifiers(product, ("nmID", "nmId", "nm_id")))
        article = next(iter(articles)) if len(articles) == 1 else None
        if len(articles) > 1:
            rid = market = None
        entries.append((row, raw, article, rid, market))
        if rid:
            rid_keys.add((row.account_id, rid))
        if market:
            market_keys.add((row.account_id, market))

    orders, by_market = {}, defaultdict(list)
    if rid_keys or market_keys:
        for order in db.scalars(select(OrderSnapshot).where(or_(
            tuple_(OrderSnapshot.account_id, OrderSnapshot.rid).in_(rid_keys),
            tuple_(OrderSnapshot.account_id, OrderSnapshot.order_id).in_(market_keys),
        ))):
            orders[order.account_id, order.rid] = order
            if order.order_id:
                by_market[order.account_id, order.order_id].append(order)
    resolved = []
    for row, raw, article, rid, market in entries:
        candidates = by_market[row.account_id, market] if market else []
        if not rid and len(candidates) == 1 and matches_article(article, candidates[0].nm_id):
            rid = candidates[0].rid
        local = orders.get((row.account_id, rid))
        if ((local and (not matches_article(article, local.nm_id) or (market and local.order_id and market != local.order_id)))
                or (rid and candidates and all(order.rid != rid for order in candidates))):
            rid = None
        resolved.append((row, raw, article, rid))
    return resolved, orders


def return_claims_for_chat(session, chat, order, chat_rid):
    from .models import ReturnSnapshot

    rid = chat_rid or (order.rid if order else None)
    if not order_chat_agrees(chat, order, rid):
        return []
    row = ReturnSnapshot
    candidates = select(row.id).where(row.account_id == chat.account_id)
    # A UNION of exact index seeks also supports old rows with the RID only
    # in the saved document and rows with only the Marketplace order number.
    lookups = [candidates.where(literal_column(RAW_RID_SQL) == rid)]
    if order and order.order_id:
        lookups.append(candidates.where(literal_column(MARKET_ID_SQL) == order.order_id))
    ids = candidates.where(row.rid == rid).union_all(*lookups)
    claims = session.scalars(select(row).where(row.id.in_(ids)).order_by(row.refreshed_at.desc(), row.id.desc())).all()
    resolved, stored_orders = resolved_claim_orders(session, claims)
    key = (chat.account_id, rid)
    linked_order = stored_orders.get(key, order)
    if resolved and not (linked_order and linked_order.chat_id):
        matched = confirmed_return_chats(session, {key}, stored_orders)
        if key not in matched or matched[key].id != chat.id:
            return []
    return [claim for claim, _, article, key in resolved
            if key == rid and order_chat_agrees(chat, linked_order, rid, article)]
