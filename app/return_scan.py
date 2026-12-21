"""One checkpointed page per hour for a WB basic token without a service secret."""
from __future__ import annotations

import json

from .models import ReturnScanProgress
from .wb_case_client import advance_claim_page


def read_scan(db, account_id):
    row = db.get(ReturnScanProgress, account_id)
    if row:
        return json.loads(row.progress_json)
    return {"archive": False, "offset": 0, "total": None, "seen_active": [], "seen_archive": [], "changed": False}


def save_scan_page(db, account_id, scan, page, total, changed):
    archived = scan["archive"]
    seen_key = "seen_archive" if archived else "seen_active"
    seen = set(scan[seen_key])
    expected, complete = advance_claim_page(seen, scan["total"], page, total)
    scan[seen_key] = sorted(seen)
    scan["changed"] = scan["changed"] or changed
    count = len(set(scan["seen_active"]).union(scan["seen_archive"]))
    row = db.get(ReturnScanProgress, account_id)
    if complete and archived:
        if row:
            db.delete(row)
        return True, count
    scan["offset"] = scan["offset"] + len(page)
    scan["total"] = expected
    if complete:
        scan.update(archive=True, offset=0, total=None)
    if not row:
        row = ReturnScanProgress(account_id=account_id)
        db.add(row)
    row.progress_json = json.dumps(scan, separators=(",", ":"))
    return False, count
