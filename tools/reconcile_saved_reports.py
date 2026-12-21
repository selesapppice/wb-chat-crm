"""Resume a read-only reconciliation of the saved Железогло report inventory.

No raw WB responses or tokens are written. A mismatch stops the batch for review.
This verifies the known inventory, not that WB has no additional reports.
"""
import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

from app.config import get_settings
from app.database import SessionLocal
from app.models import SalesReportOperation
from tools.reconcile_sales_report import reconcile
from tools.sync_order_sales import ACCOUNT, INTERVAL, _local


def load_plan(path):
    value = json.loads(path.read_text(encoding='utf-8'))
    ids = value.get('report_ids')
    if (value.get('account_id') != ACCOUNT or not isinstance(ids, list) or not ids
            or len(set(ids)) != len(ids) or any(not isinstance(i, str) or not i.isascii()
                or not i.isdecimal() or len(i) > 20 for i in ids)):
        raise ValueError('invalid_reconciliation_plan')
    results = value.get('results', {})
    if not isinstance(results, dict) or set(results) - set(ids):
        raise ValueError('invalid_reconciliation_results')
    return value


def save(path, plan):
    temporary = path.with_suffix('.tmp')
    with temporary.open('w', encoding='utf-8') as output:
        json.dump(plan, output, ensure_ascii=False, indent=2)
    temporary.replace(path)


def accepted(result):
    return (result.get('matched') is True and result.get('normalization_checked') is True
            and result.get('unparsed_purchase_rows') == 0)


def run(path, *, resume=False):
    settings = get_settings()
    if not _local(settings) or settings.demo_mode:
        raise ValueError('local_read_only_pilot_required')
    if resume:
        plan = load_plan(path)
    else:
        with SessionLocal() as db:
            ids = sorted(set(db.scalars(select(SalesReportOperation.report_id).where(
                SalesReportOperation.account_id == ACCOUNT, SalesReportOperation.report_id != ''))), key=int)
        plan = dict(account_id=ACCOUNT, report_ids=ids, results={},
                    started_at=datetime.now(timezone.utc).isoformat(),
                    scope='Saved report inventory only; no proof of completeness of WB inventory')
        with path.open('x', encoding='utf-8') as output:
            json.dump(plan, output, ensure_ascii=False, indent=2)
    for report_id in plan['report_ids']:
        if accepted(plan['results'].get(report_id, {})):
            continue
        while True:
            result = reconcile(report_id)
            plan['results'][report_id] = result
            plan['updated_at'] = datetime.now(timezone.utc).isoformat()
            save(path, plan)
            print(json.dumps({'report_id':report_id, 'status':result['status'],
                              'matched':result.get('matched'), 'completed':sum(
                                  accepted(r) for r in plan['results'].values()),
                              'total':len(plan['report_ids'])}), flush=True)
            if result['status'] != 'shared_rate_limit_wait':
                break
            time.sleep(INTERVAL)
        if not accepted(result):
            return 2
        time.sleep(INTERVAL)
    plan['completed_at'] = datetime.now(timezone.utc).isoformat()
    save(path, plan)
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--resume', action='store_true')
    args = parser.parse_args()
    try:
        code = run(args.output, resume=args.resume)
    except Exception as exc:
        print(json.dumps({'status':'batch_failed', 'error_type':type(exc).__name__}), flush=True)
        code = 1
    raise SystemExit(code)
