"""Bounded archive traversal with an atomic checkpoint per page."""
import hashlib
import json
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert

from .account_registry import is_enabled_account
from .models import SyncState, utcnow

SOURCE = "feedback_archive"
# WB rejects a page that crosses the archive window. The endpoint supports
# both sort orders, but no date range.
ARCHIVE_WINDOW = 200_000


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def read_cursor(value):
    if not value:
        return {"offset": 0, "edge": "", "signature": "", "done": False}
    data = json.loads(value)
    if (not isinstance(data, dict) or type(data.get("offset")) is not int or data["offset"] < 0
            or type(data.get("done")) is not bool
            or ("until" in data and not data["until"])
            or any(not isinstance(data.get(key), str) or (data[key] and
                (len(data[key]) != 64 or any(c not in "0123456789abcdef" for c in data[key])))
                for key in (("edge", "signature", "until") if "until" in data else ("edge", "signature")))):
        raise ValueError("Invalid archive cursor")
    return data


class _TurnReserved(Exception):
    """Another local worker took this turn. No request reached WB."""


def _archive_page(progress, rows, take):
    if not isinstance(rows, list) or len(rows) > take:
        raise ValueError("Invalid archive page")
    ids = [row.get("id") if isinstance(row, dict) else None for row in rows]
    if any(not isinstance(key, str) or not key.strip() for key in ids) or len(set(ids)) != len(ids):
        raise ValueError("Invalid archive identities")
    signature = _digest(json.dumps(ids))
    start = 0
    if progress["edge"]:
        if signature == progress["signature"]:
            return None
        # New reviews push the saved edge further into the page. Only the
        # suffix is new, but the next WB offset is based on the wire page.
        index = next((i for i, key in enumerate(ids) if _digest(key) == progress["edge"]), None)
        if index is None:
            return None
        start = index + 1
    done = len(rows) < take
    if "until" in progress:
        # The saved ID is the last review seen in descending order. Ignore
        # everything beyond it, even when newer reviews shifted the offsets.
        for index in range(start, len(ids)):
            if _digest(ids[index]) == progress["until"]:
                rows = rows[:index]
                done = True
                break
    return rows[start:], {
        **({"until": progress["until"]} if not done and "until" in progress else {}),
        "offset": progress["offset"] + max(0, len(rows) - 1),
        "edge": "" if done else _digest(ids[-1]),
        "signature": signature,
        "done": done,
    }


async def sync_archive_page(db, account_id, fetch, *, now=None, take=100, page_budget=1):
    from .case_services import _apply_official_feedback_page
    now = now or utcnow()
    if type(take) is not int or not 2 <= take <= 5000:
        raise ValueError("Archive page size must permit overlap")
    if type(page_budget) is not int or not 1 <= page_budget <= 4:
        raise ValueError("Invalid archive page budget")
    identity = (SyncState.account_id == account_id, SyncState.source == SOURCE)
    state = db.scalar(select(SyncState).where(*identity))
    previous = state.cursor if state else None
    wait = 1 if page_budget > 1 else 5
    if state:
        from .wb_rate_limits import wb_http_status
        code = wb_http_status(state.last_error)
        error_delay = 5 if page_budget > 1 and code not in (401, 403, 429) else 180
        wait = {"success": 1440, "error": error_delay, "running": 5}.get(state.status, wait)
    db.rollback()
    claim = insert(SyncState).values(account_id=account_id, source=SOURCE, last_sync_at=now, status="running")
    # An expired 429 belongs to the old timestamp. Carrying it forward here
    # would make reserve_list_turn block its own retry for another three hours.
    acquired = db.execute(claim.on_conflict_do_update(
        index_elements=[SyncState.account_id, SyncState.source],
        set_={"last_sync_at": now, "status": "running", "last_error": None},
        where=(SyncState.cursor == previous) & (
            SyncState.last_sync_at.is_(None) | (SyncState.last_sync_at <= now - timedelta(minutes=wait))),
    )).rowcount
    db.commit()
    if not acquired:
        return {"changed": False, "skipped": True}

    def own_checkpoint():
        # Claim the exact checkpoint before writing. A delayed worker must
        # never rewind a newer pass, even after its running lease expires.
        owned = db.execute(update(SyncState).where(
            *identity, SyncState.last_sync_at == now, SyncState.status == "running",
            SyncState.cursor == previous,
        ).values(last_sync_at=now).execution_options(synchronize_session=False)).rowcount
        if not owned:
            db.rollback()
            return None
        return db.scalar(select(SyncState).where(*identity).execution_options(populate_existing=True))

    changed, records = False, 0
    try:
        progress = read_cursor(previous)
        if progress["done"]:
            progress = read_cursor(None)
        for turn in range(page_budget):
            if progress["offset"] + take > ARCHIVE_WINDOW and "until" not in progress:
                if not progress["edge"]:
                    raise ValueError("Missing archive boundary")
                progress = {**read_cursor(None), "until": progress["edge"]}
            size = min(take, ARCHIVE_WINDOW - progress["offset"])
            if size < 2:
                raise ValueError("Archive ranges did not meet")
            options = {"order": "dateAsc"} if "until" in progress else {}
            rows = await fetch(take=size, skip=progress["offset"], **options)
            page = _archive_page(progress, rows, size)
            state = own_checkpoint()
            if state is None:
                return {"changed": changed, "partial": True, "skipped": True, "records": records}
            if page is None:
                state.cursor = json.dumps(read_cursor(None))
                state.status = "partial"
                state.last_error = "Архив изменился или повторил страницу. Проход будет начат заново."
                state.last_changed = changed
                state.last_result_count = records
                db.commit()
                return {"changed": changed, "partial": True, "restart": True, "records": records}
            fresh, progress = page
            page_changed = _apply_official_feedback_page(db, account_id, fresh, None)
            done = progress["done"]
            checkpoint = json.dumps(progress)
            state.cursor = checkpoint
            state.status = "success" if done else "partial" if turn + 1 == page_budget else "running"
            state.last_error = None
            state.last_success_at = now
            state.last_result_count = records + len(fresh)
            state.last_changed = changed or page_changed
            if page_changed:
                state.last_change_at = now
            db.commit()
            previous = checkpoint
            records += len(fresh)
            changed |= page_changed
            if done:
                break
        return {"changed": changed, "partial": not done, "records": records, "traversed": done}
    except Exception as exc:
        db.rollback()
        state = own_checkpoint()
        result = {"changed": changed, "partial": True, "records": records}
        if state is None:
            return {**result, "skipped": True}
        state.last_changed = changed
        state.last_result_count = records
        if isinstance(exc, _TurnReserved):
            state.status = "partial"
            state.last_error = None
            result["skipped"] = True
        else:
            state.status = "error"
            code = getattr(exc, "status_code", None)
            state.last_error = type(exc).__name__ + (f" HTTP {code}" if type(code) is int else "")
            result["error"] = state.last_error
        db.commit()
        return result


async def sync_feedback_archive(db, settings, account_id, token):
    from .communication_quota import list_wait, reserve_list_turn, verified_communication_reads
    from .wb_case_client import WBCaseClient
    if settings.demo_mode or not token or not is_enabled_account(db, account_id, settings.active_account_ids):
        return {"changed": False, "skipped": True}
    verified = verified_communication_reads(account_id, token, settings)
    quota_options = {"verified": True} if verified else {}
    waiting = list_wait(db, account_id, SOURCE, token, **quota_options)
    db.rollback()
    if waiting:
        return {"changed": False, "skipped": True}
    async with WBCaseClient(token, settings.wb_feedbacks_api_base_url,
                            settings.wb_marketplace_api_base_url) as client:
        if verified:
            client.verify_communication_reads(account_id, settings)

        async def fetch(**params):
            if not reserve_list_turn(db, account_id, SOURCE, token, **quota_options):
                raise _TurnReserved()
            return await client.list_archived_feedback_page(**params)

        return await sync_archive_page(db, account_id, fetch, take=500 if verified else 100,
                                       page_budget=4 if verified else 1)
