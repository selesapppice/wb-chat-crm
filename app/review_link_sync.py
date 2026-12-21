"""Bounded official reads of explicit missing review links; never called by UI."""
from datetime import timedelta
from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from .account_registry import is_enabled_account
from .models import ReviewSnapshot, SyncState, utcnow
from .review_f12 import f12_projection, review_raw, valid_feedback_id

SOURCE = "feedback_links"


def interval_minutes(state, basic=False):
    return 180 if basic or (state and state.status == "error") else 5


class _LinkOwner(NamedTuple):
    feedback_id: str
    nm_id: str | None
    rid: str | None


def missing_links(db, account_id):
    # Scan one consistent result without retaining 100k ORM instances or their
    # raw payloads. A target encountered later in the cursor cancels the claim.
    model = ReviewSnapshot
    rows = db.execute(select(model.feedback_id, model.nm_id, model.rid, model.raw_json)
                      .where(model.account_id == account_id).order_by(model.id)
                      .execution_options(yield_per=256))
    known = set()
    claims = {}
    for own, article, rid, payload in rows:
        known.add(own)
        claims.pop(own, None)
        raw = review_raw(payload)
        for sample in (raw, f12_projection(raw) or {}):
            for key, reverse in (("childFeedbackId", "parentFeedbackId"),
                                 ("parentFeedbackId", "childFeedbackId")):
                target = sample.get(key)
                if valid_feedback_id(target) and target not in known:
                    claims.setdefault(target, {})[(own, reverse)] = _LinkOwner(own, article, rid)
    # Conflicting claims must not be resolved by arbitrary ordering.
    return [(target, reverse, row) for target, owners in sorted(claims.items())
            if len(owners) == 1 for (_, reverse), row in owners.items()]


async def sync_linked_reviews(db, account_id, fetch, *, now=None, budget=3, interval=180):
    """Reserve a durable three-hour turn before I/O, preserving list completeness."""
    from .case_services import _apply_official_feedback_page, _review_fields
    now = now or utcnow()
    if not 1 <= budget <= 3:
        raise ValueError("Link read budget must be between 1 and 3")
    state = db.scalar(select(SyncState).where(SyncState.account_id == account_id, SyncState.source == SOURCE))
    cursor = state.cursor if state else None
    db.rollback()
    claim = insert(SyncState).values(account_id=account_id, source=SOURCE,
                                    last_sync_at=now, status="running")
    acquired = db.execute(claim.on_conflict_do_update(
        index_elements=[SyncState.account_id, SyncState.source],
        set_={"last_sync_at": now, "status": "running"},
        where=(SyncState.last_sync_at.is_(None)) | (SyncState.last_sync_at <= now - timedelta(minutes=interval)),
    )).rowcount
    db.commit()
    if not acquired:
        return {"changed": False, "skipped": True}
    candidates = missing_links(db, account_id)
    # Round-robin makes unavailable old IDs unable to starve later ones.
    candidates = [item for item in candidates if not cursor or item[0] > cursor] + [
        item for item in candidates if cursor and item[0] <= cursor]
    selected = [(target, reverse, row.feedback_id, row.nm_id, row.rid)
                for target, reverse, row in candidates[:budget]]
    db.rollback()
    loaded = attempted = rejected = 0
    error = None
    for target, reverse, owner, article, rid in selected:
        attempted += 1
        inserted = False
        try:
            payload = await fetch(target)
            item = payload.get("data") if isinstance(payload, dict) and payload.get("error") is not True else None
            if isinstance(item, dict) and isinstance(item.get("feedback"), dict):
                item = item["feedback"]
            fields = _review_fields(item) if isinstance(item, dict) else None
            valid = (fields is not None and item.get("id") == target and item.get(reverse) == owner
                     and (not article or not fields["nm_id"] or fields["nm_id"] == article)
                     and (not rid or not fields["rid"] or fields["rid"] == rid))
            if valid:
                existing = db.scalar(select(ReviewSnapshot.id).where(
                    ReviewSnapshot.account_id == account_id, ReviewSnapshot.feedback_id == target))
                if existing is None:
                    # A detail response is not evidence of an answered-list filter.
                    _apply_official_feedback_page(db, account_id, [item], None)
                    inserted = True
            else:
                rejected += 1
            state = db.scalar(select(SyncState).where(SyncState.account_id == account_id, SyncState.source == SOURCE))
            state.cursor = target
            db.commit()
            loaded += int(inserted)
        except Exception as exc:
            db.rollback()
            # Do not log payloads, identifiers, tokens or exception messages.
            code = getattr(exc, "status_code", None)
            if code == 404:
                rejected += 1
                state = db.scalar(select(SyncState).where(SyncState.account_id == account_id, SyncState.source == SOURCE))
                state.cursor = target
                db.commit()
                continue
            error = type(exc).__name__
            if type(code) is int and 100 <= code <= 599:
                error += f" HTTP {code}"
            break
    state = db.scalar(select(SyncState).where(SyncState.account_id == account_id, SyncState.source == SOURCE))
    state.status = "error" if error else "partial" if rejected or len(candidates) > loaded else "success"
    state.last_error = error or ("Linked review response did not confirm the requested relationship" if rejected else None)
    state.last_result_count = loaded
    state.last_changed = bool(loaded)
    if not error:
        state.last_success_at = now
    if loaded:
        state.last_change_at = now
    db.commit()
    return {"changed": bool(loaded), "loaded": loaded, "attempted": attempted,
            "partial": state.status != "success", "error": error}


async def sync_review_links(db, settings, account_id, token):
    from .wb_case_client import WBCaseClient, basic_wb_token, WBCaseHTTPError
    from .models import CommunicationListSlot
    if settings.demo_mode or not token or not is_enabled_account(db, account_id, settings.active_account_ids):
        return {"changed": False, "skipped": True}
    from .communication_quota import list_wait, verified_communication_reads
    verified = verified_communication_reads(account_id, token, settings)
    waiting = list_wait(db, account_id, SOURCE, token, verified=verified)
    db.rollback()
    if waiting:
        return {"changed": False, "skipped": True, "loaded": 0}
    basic = not verified and basic_wb_token(token)
    state = db.scalar(select(SyncState).where(SyncState.account_id == account_id, SyncState.source == SOURCE))
    interval = interval_minutes(state, basic)
    db.rollback()
    async with WBCaseClient(token, settings.wb_feedbacks_api_base_url,
                            settings.wb_marketplace_api_base_url) as client:
        if verified:
            client.verify_communication_reads(account_id, settings)

        async def fetch(target):
            if basic:
                now = utcnow()
                slot = insert(CommunicationListSlot).values(account_id=account_id, last_source=SOURCE, reserved_at=now)
                acquired = db.execute(slot.on_conflict_do_update(
                    index_elements=[CommunicationListSlot.account_id],
                    set_={"last_source": SOURCE, "reserved_at": now},
                    where=CommunicationListSlot.reserved_at <= now-timedelta(minutes=12),
                )).rowcount
                db.commit()
                if not acquired:
                    raise WBCaseHTTPError(429, "Shared basic-token interval is reserved")
            return await client.get_feedback(target, retry=False)
        return await sync_linked_reviews(db, account_id, fetch, budget=1 if basic else 3, interval=interval)
