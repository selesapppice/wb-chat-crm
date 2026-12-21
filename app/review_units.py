"""One counted review per confirmed original/supplement pair, within a cabinet."""
from sqlalchemy import select, case, func, or_
from sqlalchemy.orm import load_only

from .models import ReviewSnapshot
from .review_details import _account_edges, _linked_pairs
from .review_f12 import review_raw


REVIEW_CACHE_SECONDS = 600


def review_revision(db, account):
    """Cheap fingerprint of one cabinet's review rows for per-cabinet caches.

    The in-process write counter covers ORM edits that leave the timestamps untouched."""
    from .response_cache import write_generation
    model = ReviewSnapshot
    mine = model.account_id == account
    # Separate subqueries let SQLite answer each aggregate from its own index (90 ms -> 1 ms).
    row = db.execute(select(*(select(value).where(mine).scalar_subquery() for value in (
        func.count(), func.max(model.id), func.max(model.updated_at), func.max(model.last_seen_at))))).one()
    return repr((*row, write_generation(model.__tablename__, account)))


def review_key_map(db, accounts):
    """Links never cross cabinets, so each cabinet's map is cached separately."""
    from .response_cache import get_or_compute
    result = {}
    for account in accounts:
        result.update(get_or_compute(db, ("review_key_map", account), [account],
                                     lambda account=account: _review_key_map(db, [account]),
                                     ttl=REVIEW_CACHE_SECONDS, current=review_revision(db, account)))
    return result


def _review_key_map(db, accounts):
    """Resolve only rows carrying a link, without loading every review's content."""
    from .review_f12 import F12_KEY
    model = ReviewSnapshot
    valid = case((func.json_valid(model.raw_json) == 1, model.raw_json), else_="{}")
    paths = ("$.parentFeedbackId", "$.childFeedbackId",
             f"$.{F12_KEY}.parentFeedbackId", f"$.{F12_KEY}.childFeedbackId")
    rows = list(db.scalars(select(model).options(load_only(
        model.id, model.account_id, model.feedback_id, model.nm_id, model.rid, model.raw_json,
    )).where(model.account_id.in_(accounts), or_(*(func.json_extract(valid, path).is_not(None) for path in paths)))))
    if not rows:
        return {}
    pairs = _linked_pairs(db, rows, {row.id: review_raw(row.raw_json) for row in rows})
    result = {}
    for original, child in pairs.values():
        key = original.account_id, original.feedback_id
        result[key] = key
        result[child.account_id, child.feedback_id] = key
    return result


_BATCH = 256


def _pairs_for_account(db, query, account, lightweight):
    """Only reviews touching an edge can be paired. Keep the existing conflict checks."""
    ids = set()
    for own, parent, child, source, seller_parent, seller_child in _account_edges(db, account):
        ids.add(own)
        ids.update(key for key in (parent, child) if isinstance(key, str))
        if source == "seller_internal_fetch":
            ids.update(key for key in (seller_parent, seller_child) if isinstance(key, str))
    if not ids:
        return {}
    # A link can appear on one end only. Include both sides even across batches.
    keys = list(ids)
    candidates = []
    for start in range(0, len(keys), _BATCH):
        result = db.execute(query.where(ReviewSnapshot.account_id == account,
                                        ReviewSnapshot.feedback_id.in_(keys[start:start + _BATCH])))
        candidates.extend(result if lightweight else result.scalars())
    raw = {row.id: review_raw(row.raw_json) for row in candidates}
    return _linked_pairs(db, candidates, raw)


def review_units(db, accounts, *, lightweight=False):
    """Yield (original, current, supplement); ambiguous links remain separate.

    The original owns the incoming date and identity. The confirmed supplement
    carries the current content. Neither rows nor their source history are edited.
    """
    model = ReviewSnapshot
    fields = (model.id, model.account_id, model.feedback_id, model.rid, model.nm_id,
              model.review_created_at, model.last_seen_at, model.raw_json, model.rating,
              model.current_text, model.current_pros, model.current_cons, model.media_json,
              model.seller_answer_text, model.seller_answer_status, model.seller_answer_updated_at,
              model.status_code, model.status_explicit, model.status_raw)
    if lightweight and any(isinstance(row, model)
                           for group in (db.identity_map.values(), db.new, db.deleted) for row in group):
        lightweight = False
    query = select(*fields) if lightweight else select(model).options(load_only(*fields))
    accounts = tuple(dict.fromkeys(accounts))
    # Keep one cursor in the original order; unlinked rows never enter a global
    # list, a closure or the two directional link maps.
    result = db.execute(query.where(model.account_id.in_(accounts)).execution_options(yield_per=_BATCH))
    pairs = {}
    for account in accounts:
        pairs.update(_pairs_for_account(db, query, account, lightweight))
    seen = set()
    for row in result if lightweight else result.scalars():
        pair = pairs.pop(row.id, None)
        if pair is None:
            yield row, row, None
            continue
        original, current = pair
        if original.id not in seen:
            seen.add(original.id)
            yield original, current, current
