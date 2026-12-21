"""Compare a complete WB report with its stored sale/return projection."""
from collections import Counter, defaultdict
from decimal import Decimal

from sqlalchemy import select

from .models import SalesReportOperation
from .sales_report import _normalize


def compare_report(db, account_id, report_id, rows, *, complete):
    if not complete:
        return {"status": "incomplete_source", "matched": False}
    expected, excluded = {}, Counter()
    unparsed_purchases = 0
    for raw in rows:
        if not isinstance(raw, dict) or str(raw.get("reportId")) != report_id:
            raise ValueError("report_scope_mismatch")
        fact = _normalize(raw)
        if fact is None:
            excluded["not_stored_by_sales_projection"] += 1
            # An accounting line is expected to be excluded; a labelled sale or
            # return that the normalizer rejects needs separate investigation.
            unparsed_purchases += raw.get("sellerOperName") in {"Продажа", "Возврат"}
            continue
        key = fact["rrd_id"]
        if key in expected and fact != expected[key]:
            raise ValueError("conflicting_source_rows")
        expected[key] = fact
    stored = {r.rrd_id: r for r in db.scalars(select(SalesReportOperation).where(
        SalesReportOperation.account_id == account_id, SalesReportOperation.report_id == report_id))}
    missing, extra = expected.keys() - stored.keys(), stored.keys() - expected.keys()
    fields, different = Counter(), 0
    for key in expected.keys() & stored.keys():
        changes = [field for field, value in expected[key].items() if getattr(stored[key], field) != value]
        fields.update(changes)
        different += bool(changes)

    def totals(facts):
        amounts, counts, unknown = defaultdict(Decimal), Counter(), Counter()
        for fact in facts:
            operation, currency = fact["operation"], fact["currency"]
            counts[operation] += 1
            if fact["amount"] is None or currency is None:
                unknown[operation] += 1
            else:
                amounts[operation, currency] += Decimal(fact["amount"])
        return {"counts": dict(counts), "unknown_amount": dict(unknown),
                "amounts": [{"operation": k[0], "currency": k[1], "amount": format(v, ".2f")}
                            for k, v in sorted(amounts.items())]}

    return {"status": "compared", "matched": not (missing or extra or different),
            "scope": "Stored sale/return projection, not the full accounting report or buyer payout ledger",
            "source_rows": len(rows), "source_projected_rows": len(expected), "stored_rows": len(stored),
            "excluded_source_rows": dict(excluded), "normalization_checked": True,
            "unparsed_purchase_rows": unparsed_purchases,
            "missing_rows": len(missing), "extra_rows": len(extra),
            "different_rows": different, "different_fields": dict(fields),
            "source_totals": totals(expected.values()),
            "stored_totals": totals({k: getattr(r,k) for k in ("operation", "currency", "amount")} for r in stored.values())}
