"""Bounded read-only comparison by WB report ID after the history import finishes."""
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from sqlalchemy import select, func

from app.config import get_settings
from app.database import SessionLocal
from app.models import Account, SalesReportOperation as Line, SyncState
from app.account_registry import expected_supplier_id
from app.services import account_token
from app.case_services import check_account_binding
from app.sales_reconciliation import compare_report
from tools.sync_order_sales import ACCOUNT, URL, FIELDS, LIMIT, INTERVAL, _local, _reserve, _rate_limit, _cursor


def reconcile(report_id=None):
    if report_id is not None and (not isinstance(report_id, str) or not report_id.isascii()
                                  or not report_id.isdecimal() or len(report_id) > 20):
        return {"status": "invalid_report_id"}
    settings = get_settings()
    if not _local(settings) or settings.demo_mode:
        return {"status": "local_read_only_pilot_required"}
    with SessionLocal() as db:
        if str(db.get_bind().url) != settings.database_url:
            return {"status": "database_mismatch"}
        auto = db.scalar(select(SyncState).where(SyncState.account_id==ACCOUNT, SyncState.source=="finance_sales_auto"))
        if not auto or auto.status != "success" or not auto.last_success_at:
            return {"status": "history_import_not_finished"}
        account = db.get(Account, ACCOUNT)
        supplier, token = expected_supplier_id(db, ACCOUNT), account_token(settings, ACCOUNT)
        if not account or not account.enabled or not supplier or not token or not check_account_binding(token, supplier):
            return {"status": "unconfirmed_account"}
        # A completed older report with a meaningful but bounded sample.
        if report_id is None:
            report_id = db.scalar(select(Line.report_id).where(Line.account_id==ACCOUNT, Line.report_id!="").group_by(
                Line.report_id).having(func.count().between(100,5000),
                func.max(Line.event_date) < (datetime.now(timezone.utc)-timedelta(days=31)).date()
            ).order_by(func.max(Line.event_date).desc()).limit(1))
        # An explicit ID may come from WB's report inventory and have no stored
        # sale/return rows yet. Compare it too; an empty projection is not assumed.
        if not report_id:
            return {"status": "no_control_report"}
        rows, cursor, terminal = [], 0, False
        db.rollback()
        with httpx.Client(timeout=120, trust_env=False, follow_redirects=False) as client:
            for page in range(3):
                if page:
                    # The foreground tool yields while this worker waits.
                    time.sleep(INTERVAL)
                db.expire_all()
                if not db.get(Account, ACCOUNT).enabled or expected_supplier_id(db, ACCOUNT) != supplier:
                    return {"status": "binding_changed"}
                if not _reserve(db):
                    return {"status": "shared_rate_limit_wait"}
                response = client.post(URL+"/"+report_id, headers={"Authorization":token},
                    json={"limit":LIMIT,"rrdId":cursor,"fields":FIELDS})
                print(json.dumps({"page":page+1,"http":response.status_code}), flush=True)
                if response.status_code == 204:
                    terminal = True
                    break
                if response.status_code == 429:
                    return {"status":"wb_rate_limited", "retry_at":_rate_limit(db,response)}
                if response.status_code != 200:
                    return {"status":"wb_error","http":response.status_code}
                payload = response.json()
                part = payload.get("data") if isinstance(payload,dict) else payload
                if not isinstance(part,list) or not part or len(part)>LIMIT:
                    return {"status":"invalid_page"}
                if any(not isinstance(r,dict) or str(r.get("reportId"))!=report_id for r in part):
                    return {"status":"report_scope_mismatch"}
                end = _cursor(part[-1]["rrdId"])
                if any(not cursor < _cursor(r["rrdId"]) <= end for r in part):
                    return {"status":"invalid_cursor"}
                cursor=end
                rows.extend(part)
        db.expire_all()
        if expected_supplier_id(db,ACCOUNT)!=supplier or not db.get(Account,ACCOUNT).enabled:
            return {"status":"binding_changed"}
        result=compare_report(db,ACCOUNT,report_id,rows,complete=terminal)
        result.update(account_id=ACCOUNT,report_id=report_id,terminal_204=terminal,
                      checked_at=datetime.now(timezone.utc).isoformat())
        if terminal:
            destination=Path('D:/WB_CRM/Temp')/('sales-reconciliation-'+datetime.now().strftime('%Y%m%d-%H%M%S-%f')+'.json')
            with destination.open('x',encoding='utf-8') as output:
                json.dump(result,output,ensure_ascii=False,indent=2)
            result['evidence_file']=str(destination)
        return result


if __name__=='__main__':
    try:
        print(json.dumps(reconcile(),ensure_ascii=False),flush=True)
    except Exception:
        # HTTP exceptions may include credentials or full financial rows.
        print(json.dumps({"status":"reconciliation_failed"}),flush=True)
        raise SystemExit(1) from None
