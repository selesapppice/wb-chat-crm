"""Read-only financial evidence for the order drawer, separate from CRM payments."""
from datetime import timezone
from decimal import Decimal, InvalidOperation
import re

from sqlalchemy import select, exists, or_, tuple_
from sqlalchemy.orm import aliased

from .account_registry import expected_supplier_id
from .analytics_calendar import business_day
from .models import Account, SalesReportOperation as Line
from .return_links import order_chat_agrees


def _text(value, limit=180):
    if isinstance(value, str) and 0 < len(value.strip()) <= limit:
        return value.strip()
    return None


def _day(value):
    day = business_day(value)
    return day if day and day.year >= 2000 else None


def _amount(value):
    try:
        number = Decimal(str(value))
        if number.is_finite() and 0 < number < 10**16 and number == number.quantize(Decimal(".01")):
            return format(number, ".2f")
    except (ValueError, InvalidOperation):
        pass
    return None


def _percent(value):
    try:
        number = Decimal(str(value))
        if number.is_finite() and 0 <= number < 100:
            return format(number.quantize(Decimal(".01")), "f")
    except (ValueError, InvalidOperation):
        pass
    return None


def calculated_price(retail_price_with_disc, spp):
    """Estimate the buyer price after SPP from the discount fields provided by WB."""
    try:
        base, percent = Decimal(retail_price_with_disc), Decimal(spp)
    except (TypeError, ValueError, InvalidOperation):
        return None
    if not (base.is_finite() and percent.is_finite() and base > 0 and 0 <= percent < 100):
        return None
    return format((base * (100 - percent) / 100).quantize(Decimal(".01")), "f")


def _normalize(row):
    if not isinstance(row, dict):
        return None
    kind = row.get("docTypeName")
    qty = row.get("quantity")
    if (not isinstance(kind, str) or kind != row.get("sellerOperName")
            or type(qty) not in (int, float) or qty != 1):
        return None
    operation = {"Продажа": "sale", "Возврат": "return"}.get(kind)
    rid = row.get("srid")
    nm, key, report = str(row.get("nmId")), str(row.get("rrdId")), str(row.get("reportId"))
    if (not operation or not _text(rid) or rid.strip() != rid or not re.fullmatch("[1-9][0-9]{0,79}", nm)
            or not re.fullmatch("[1-9][0-9]{0,31}", key) or not re.fullmatch("[1-9][0-9]{0,31}", report)):
        return None
    currency = (_text(row.get("currency"), 3) or "").upper()
    return dict(rrd_id=key, report_id=report, rid=rid, nm_id=nm, operation=operation,
                order_date=_day(row.get("orderDt")), event_date=_day(row.get("saleDt")),
                amount=_amount(row.get("retailAmount")), currency=currency if re.fullmatch("[A-Z]{3}", currency) else None,
                retail_price_with_disc=_amount(row.get("retailPriceWithDisc")), spp=_percent(row.get("spp")),
                warehouse=_text(row.get("officeName")), title=_text(row.get("title"), 500),
                vendor_code=_text(row.get("vendorCode")), brand=_text(row.get("brandName")),
                subject=_text(row.get("subjectName")))


def save_sales_page(db, account_id, supplier_id, rows, observed_at):
    """Caller owns the transaction. A replay never creates another operation."""
    account = db.get(Account, account_id)
    if not account or not account.enabled or not supplier_id or expected_supplier_id(db, account_id) != supplier_id:
        raise ValueError("sales_report_account_mismatch")
    if not observed_at.tzinfo:
        raise ValueError("sales_report_timestamp")
    # The repository belongs to the confirmed cabinet, not its current chat
    # list. Store source facts even when the buyer has never contacted support.
    # Exact purchase/article matching happens when projecting a chat's drawer.
    candidates = {}
    conflicts = set()
    for row in rows:
        data = _normalize(row)
        if not data:
            continue
        key = data["report_id"], data["rrd_id"]
        if key in candidates and candidates[key] != data:
            conflicts.add(key)
            continue
        candidates[key] = data
    keys = sorted(candidates.keys() - conflicts)
    added = updated = 0
    for start in range(0, len(keys), 200):
        batch = keys[start:start+200]
        existing = {(line.report_id, line.rrd_id): line for line in db.scalars(select(Line).where(
            Line.account_id == account_id, tuple_(Line.report_id, Line.rrd_id).in_(batch)))}
        for key in batch:
            if key not in existing:
                db.add(Line(account_id=account_id, observed_at=observed_at.astimezone(timezone.utc), **candidates[key]))
                added += 1
                continue
            line, data = existing[key], candidates[key]
            # A replay can supply previously absent facts, but cannot silently
            # rewrite an established operation or combine incompatible amounts.
            if any(getattr(line, field) is not None and value is not None
                   and getattr(line, field) != value for field, value in data.items()):
                conflicts.add(key)
                continue
            previous = line.observed_at
            previous = previous.replace(tzinfo=timezone.utc) if previous.tzinfo is None else previous
            if observed_at < previous:
                continue
            missing = {field: value for field, value in data.items()
                       if getattr(line, field) is None and value is not None}
            if missing:
                for field, value in missing.items():
                    setattr(line, field, value)
                line.observed_at = observed_at.astimezone(timezone.utc)
                updated += 1
    db.flush()
    return {"added": added, "updated": updated, "matched": len(set(keys) - conflicts), "conflicts": len(conflicts)}


def active_sales_rows():
    """Keep legacy evidence, but do not count it again after exact re-import."""
    canonical = aliased(Line)
    replacement = exists(select(1).where(
        canonical.account_id == Line.account_id, canonical.report_id != "",
        canonical.rrd_id == Line.rrd_id, canonical.rid == Line.rid,
        canonical.nm_id == Line.nm_id, canonical.operation == Line.operation)).correlate(Line)
    return or_(Line.report_id != "", ~replacement)


def report_for_chat(db, chat, order, rid, article):
    if (chat.is_demo or not order or order.chat_id != chat.id or not article or order.nm_id != article
            or not order_chat_agrees(chat, order, rid, article, require_card_rid=True)):
        return None, {}
    lines = db.scalars(select(Line).where(active_sales_rows(), Line.account_id == chat.account_id, Line.rid == rid,
                                           Line.nm_id == article).order_by(Line.event_date, Line.rrd_id)).all()
    if not lines:
        return None, {}
    facts = {}
    for key in ("order_date", "warehouse", "title", "vendor_code", "brand", "subject"):
        values = {getattr(line, key) for line in lines if getattr(line, key)}
        if len(values) == 1:
            value = values.pop()
            facts[key] = value.isoformat() if key == "order_date" else value
    rows = [dict(operation=line.operation, report_id=line.report_id or None, rrd_id=line.rrd_id,
                 order_date=line.order_date.isoformat() if line.order_date else None,
                 event_date=line.event_date.isoformat() if line.event_date else None,
                 amount=line.amount, currency=line.currency, warehouse=line.warehouse,
                 calculated_price=calculated_price(line.retail_price_with_disc, line.spp)
                 if line.operation == "sale" else None) for line in lines]
    stamp = max((line.observed_at if line.observed_at.tzinfo else line.observed_at.replace(tzinfo=timezone.utc))
                for line in lines)
    return {"rows": rows, "observed_at": stamp.isoformat()}, facts
