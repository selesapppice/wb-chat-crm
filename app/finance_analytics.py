"""Read-only reconciliation of recorded payments and WB claims, by cabinet."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import select, tuple_

from .account_registry import analytics_account_ids
from .analytics_calendar import business_day, in_period
from .config import get_settings
from .models import Chat, ManagerReport, ManagerReportOperation, ReturnSnapshot, SalesReportOperation
from .report_filters import report_article
from .report_operations import OPERATION_LABELS, RETURN_TYPES
from .report_periods import _start_consistent_read, period_parameters
from .reporting import DbSession
from .response_cache import cached_endpoint
from .sales_report import active_sales_rows
from .return_events import return_events
from .return_links import RID, confirmed_return_chats, identifiers, matches_article, order_chat_agrees, resolved_claim_orders
from .review_catalog import product_cards, product_fields
from .return_workspace import CREATED, _claim_date, claim_status_label
from .review_f12 import review_raw

router = APIRouter()
Period = Literal["all", "day", "week", "month", "custom"]
Group = Literal["all", "returns", "expenses", "duplicates", "unmatched", "undated", "claims_without_payment", "wb_history", "wb_sales"]


def _sales_amounts(rows):
    """Keep WB report money separate from the CRM payout ledger and by currency."""
    totals = defaultdict(Decimal)
    unknown = 0
    for row in rows:
        try:
            value = Decimal(row.amount) if row.amount is not None else None
        except (InvalidOperation, ValueError):
            value = None
        if value is None or not value.is_finite() or not row.currency:
            unknown += 1
        else:
            totals[row.currency] += value
    return [{"currency": currency, "amount": format(value, ".2f")}
            for currency, value in sorted(totals.items())], unknown


@dataclass(frozen=True)
class Claim:
    account: str
    number: str
    article: str | None
    order: str | None
    day: date | None
    status: str
    consistent: bool

    @property
    def href(self):
        return "/workspace?" + urlencode(dict(section="returns", account_id=self.account, request_number=self.number))


def _claims(db, accounts):
    model = ReturnSnapshot
    rows = db.scalars(select(model).where(model.account_id.in_(accounts))).all()
    result = {}
    for i in range(0, len(rows), 200):
        resolved, _ = resolved_claim_orders(db, rows[i:i+200])
        for row, raw, article, rid in resolved:
            original = review_raw(row.raw_json)
            day = business_day(_claim_date(raw, original, CREATED, row.source))
            numbers = identifiers(raw, ("ID", "id", "claimId", "claimID", "claim_id", "requestNumber"))
            articles = identifiers(raw, ("nmID", "nmId", "nm_id"))
            if isinstance(raw.get("productDetails"), dict):
                articles.update(identifiers(raw["productDetails"], ("nmID", "nmId", "nm_id")))
            consistent = (not numbers or numbers == {row.request_number}) and len(articles) <= 1
            if (row.rid or identifiers(raw, RID)) and not rid:
                consistent = False
            result[row.account_id, row.request_number] = Claim(
                row.account_id, row.request_number, article, rid, day, claim_status_label(row, original), consistent)
    return result


def _operations(db, accounts):
    # One row per active ledger entry. Never sum the legacy report fields,
    # order price, claim price or sale history together with the ledger.
    op, rep = ManagerReportOperation, ManagerReport
    query = select(op.id, op.account_id, op.report_id, rep.chat_id, report_article().label("article"),
                   rep.product_name, op.operation_type, op.operation_date, op.amount_kopecks,
                   op.return_request_number, op.order_rid).select_from(op).join(
        rep, (rep.id == op.report_id) & (rep.account_id == op.account_id)
    ).join(Chat, (Chat.id == rep.chat_id) & (Chat.account_id == rep.account_id)).where(
        op.account_id.in_(accounts), op.voided_at.is_(None), op.operation_type.in_(tuple(OPERATION_LABELS)),
        rep.excluded_from_statistics.is_(False))
    if not get_settings().demo_mode:
        query = query.where(Chat.is_demo.is_(False))
    return db.execute(query.order_by(op.operation_date.desc().nulls_last(), op.id.desc())).all()


def _match(row, claim):
    if not claim:
        return "Заявка с этим номером не найдена в кабинете."
    if not claim.consistent:
        return "Идентификаторы в данных заявки WB расходятся."
    if not matches_article(row.article, claim.article):
        return "Артикул в заявке отличается от артикула в отчёте."
    if row.order_rid and claim.order and row.order_rid != claim.order:
        return "Указаны разные заказы в заявке и в операции."
    return None


def _history(db, accounts):
    orders = defaultdict(list)
    rows = list(return_events(db, accounts))
    for row in rows:
        if row.rid:
            orders[row.account_id, row.rid].append(row.nm_id)
    return orders, rows


def _history_items(db, window, claims, operations):
    # A sales-return record does not prove a specific manual payment. Only
    # show references for the same cabinet/order, and never add its price.
    keys = list({(row.account_id, row.rid) for row in window if row.rid})
    chats = {}
    for i in range(0, len(keys), 200):
        chats.update(confirmed_return_chats(db, set(keys[i:i+200])))
    by_order, by_op = defaultdict(list), defaultdict(list)
    for c in claims.values():
        if c.consistent and c.order:
            by_order[c.account, c.order].append(c)
    for op in operations:
        c = claims.get((op.account_id, op.return_request_number))
        if c and _match(op, c):
            continue
        rid = op.order_rid or (c.order if c else None)
        if rid:
            by_op[op.account_id, rid].append(op)
    for row in window:
        key = row.account_id, row.rid
        chat = chats.get(key)
        href = None
        if chat and chat.account_id == row.account_id and order_chat_agrees(chat, None, row.rid, row.nm_id):
            href = "/?" + urlencode(dict(account_id=row.account_id, chat_id=chat.id))
        matches = [c for c in by_order[key] if matches_article(c.article, row.nm_id)]
        claim = matches[0] if len(matches) == 1 else None
        issues = ["По этому заказу несколько заявок WB."] if len(matches) > 1 else []
        day = row.day
        yield dict(account_id=row.account_id, article=row.nm_id, sale_id=row.sale_id,
                   day=day.isoformat() if day else None, href=href,
                   chat_id=chat.id if href else None, claim_href=claim.href if claim else None,
                   request_number=claim.number if claim else None, issues=issues,
                   related_ids=[op.id for op in by_op[key] if matches_article(row.nm_id, op.article)])


def _signatures(row):
    # A match is a prompt to check the original records. It cannot prove a duplicate.
    kind = row.operation_type
    if kind in RETURN_TYPES:
        if row.return_request_number:
            yield row.account_id, "claim", row.return_request_number, row.amount_kopecks
        if row.order_rid:
            yield row.account_id, "order", row.order_rid, row.amount_kopecks
    elif row.operation_date:
        for src, ref in (("claim", row.return_request_number), ("order", row.order_rid)):
            if ref:
                yield row.account_id, src, ref, kind, row.operation_date, row.amount_kopecks


def _size():
    return dict(count=0, amount_kopecks=0, return_count=0, return_amount_kopecks=0)


def _add(counts, row):
    counts["count"] += 1
    counts["amount_kopecks"] += row.amount_kopecks
    if row.operation_type in RETURN_TYPES:
        counts["return_count"] += 1
        counts["return_amount_kopecks"] += row.amount_kopecks


def finance_analytics(db, account_id="all", period="all", anchor=None, date_from=None, date_to=None,
                      operation_type="", article="", group="all", page=1, page_size=20, *, export_all=False, sale_id=""):
    if operation_type and operation_type not in OPERATION_LABELS:
        raise HTTPException(422, "Неизвестный вид операции")
    start = end = None
    if period != "all":
        span = period_parameters(account_id, period, anchor, date_from, date_to, "", "")
        start, end = span.start, span.end
    _start_consistent_read(db)
    accounts = set(analytics_account_ids(db, account_id))
    claims = _claims(db, accounts)
    history, history_rows = _history(db, accounts)
    # A link from the overview is a separately pinned record. It never
    # changes the selected period, export or payment totals.
    focused = None
    if sale_id and account_id != "all" and len(accounts) == 1:
        focused = next((r for r in history_rows if r.sale_id == sale_id), None)
    history_rows = [r for r in history_rows if (not article or r.nm_id == article)
                    and in_period(r.day, start, end)]
    sales_rows = db.scalars(select(SalesReportOperation).where(
        active_sales_rows(), SalesReportOperation.account_id.in_(accounts), SalesReportOperation.operation == "return",
    ).order_by(SalesReportOperation.event_date.desc().nulls_last(), SalesReportOperation.rrd_id.desc())).all()
    sales_rows = [r for r in sales_rows if (not article or r.nm_id == article)
                  and in_period(r.event_date, start, end)]
    sales_amounts, sales_unknown = _sales_amounts(sales_rows)
    operations = _operations(db, accounts)
    by_ref = defaultdict(list)
    paid = set()
    for row in operations:
        for signature in _signatures(row):
            by_ref[signature].append(row.id)
        key = row.account_id, row.return_request_number
        if row.operation_type == "in_lk" and not _match(row, claims.get(key)):
            paid.add(key)

    def history_count(account, order, sku):
        return sum(matches_article(sku, hist_sku) for hist_sku in history.get((account, order), ()))

    missing = [c for key, c in claims.items() if key not in paid and (not article or c.article == article)
               and in_period(c.day, start, end)]
    totals = dict(**_size(), duplicate_count=0, unmatched_count=0, undated_count=0,
                  claims_without_payment=len(missing), wb_history_count=len(history_rows),
                  wb_sales_count=len(sales_rows), wb_sales_amounts=sales_amounts,
                  wb_sales_amount_unknown_count=sales_unknown, net_loss_kopecks=None)
    channels = {code: dict(code=code, label=label, count=0, amount_kopecks=0)
                for code, label in OPERATION_LABELS.items()}
    products = {}
    selected = []
    for row in operations:
        if article and row.article != article:
            continue
        day = row.operation_date
        if day is None:
            totals["undated_count"] += 1
        within = in_period(day, start, end)
        if not within and not (group == "undated" and day is None):
            continue
        code = row.operation_type
        candidate = claims.get((row.account_id, row.return_request_number))
        problem = _match(row, candidate) if row.return_request_number or code == "in_lk" else None
        claim = None if problem else candidate
        unmatched = code == "in_lk" and bool(problem)
        matches = [by_ref[sig] for sig in _signatures(row) if len(by_ref[sig]) > 1]
        if within:
            _add(totals, row)
            totals["unmatched_count"] += int(unmatched)
            totals["duplicate_count"] += int(bool(matches))
            channels[code]["count"] += 1
            channels[code]["amount_kopecks"] += row.amount_kopecks
            key = (row.account_id, row.article)
            if key not in products:
                products[key] = dict(account_id=row.account_id, article=row.article, name=row.product_name, **_size())
            _add(products[key], row)
        if operation_type and operation_type != code:
            continue
        if (group == "all" or (group == "returns" and code in RETURN_TYPES)
                or (group == "expenses" and code not in RETURN_TYPES)
                or (group == "duplicates" and matches) or (group == "unmatched" and unmatched)
                or (group == "undated" and day is None)):
            selected.append((row, claim, problem, matches))

    n, amount = totals["return_count"], totals["return_amount_kopecks"]
    totals.update(return_average_kopecks=(2 * amount + n) // (2 * n) if n else None,
                  expense_count=totals["count"] - n, expense_amount_kopecks=totals["amount_kopecks"] - amount)
    for row in history_rows:
        key = row.account_id, row.nm_id
        if key not in products:
            products[key] = dict(account_id=row.account_id, article=row.nm_id, name=None, **_size())
        product = products[key]
        product["wb_history_count"] = product.get("wb_history_count", 0) + 1
    keys = list(products)
    for i in range(0, len(keys), 200):
        for key, card in product_cards(db, keys[i:i+200]).items():
            products[key]["name"] = product_fields({}, card)["product_name"] or products[key]["name"]
    # Legacy articles can have several titles over time. Use the latest saved
    # non-empty title from the same seller and SKU if the catalogue is missing.
    unnamed = [key for key in keys if key[1] and not products[key]["name"]]
    for i in range(0, len(unnamed), 200):
        names = select(Chat.account_id, Chat.article, Chat.product).where(
            tuple_(Chat.account_id, Chat.article).in_(unnamed[i:i+200]), Chat.product.is_not(None)
        ).order_by(Chat.updated_at.desc(), Chat.id.desc())
        if not get_settings().demo_mode:
            names = names.where(Chat.is_demo.is_(False))
        for account, sku, name in db.execute(names):
            item = products[account, sku]
            if not item["name"] and name.strip() and name.strip() != "Товар не определён":
                item["name"] = name.strip()
                item["name_source"] = "chat"
    for product in products.values():
        product.setdefault("wb_history_count", 0)
        product["expense_count"] = product["count"] - product["return_count"]
        product["expense_amount_kopecks"] = product["amount_kopecks"] - product["return_amount_kopecks"]
    if group == "claims_without_payment":
        selected = sorted(missing, key=lambda c: (c.day or date.min, c.account, c.number), reverse=True)
    elif group == "wb_history":
        selected = history_rows
    elif group == "wb_sales":
        selected = sales_rows
    if export_all and len(selected) > 100_000:
        raise HTTPException(413, "Больше 100 000 строк. Сократите период выгрузки.")
    window = selected if export_all else selected[(page-1)*page_size:page*page_size]
    items = []
    if group == "wb_history":
        items = list(_history_items(db, window, claims, operations))
        window = []
    elif group == "wb_sales":
        keys = list({(row.account_id, row.rid) for row in window})
        chats = {}
        for offset in range(0, len(keys), 200):
            chats.update(confirmed_return_chats(db, set(keys[offset:offset + 200])))
        items = [dict(account_id=row.account_id, article=row.nm_id, rrd_id=row.rrd_id, report_id=row.report_id or None,
                      day=row.event_date.isoformat() if row.event_date else None,
                      amount=row.amount, currency=row.currency,
                      href=("/?" + urlencode(dict(account_id=row.account_id, chat_id=chats[(row.account_id, row.rid)].id)))
                      if (row.account_id, row.rid) in chats and matches_article(
                          chats[(row.account_id, row.rid)].article, row.nm_id) else None)
                 for row in window]
        window = []
    for entry in window:
        if group == "claims_without_payment":
            c = entry
            items.append(dict(operation_id=None, report_id=None, account_id=c.account, article=c.article,
                              day=c.day.isoformat() if c.day else None, type_label=c.status or "Заявка WB",
                              amount_kopecks=None, request_number=c.number, claim_href=c.href, href=c.href,
                              issues=["Нет связанной операции возврата через ЛК в CRM."], related_ids=[],
                              history_count=history_count(c.account, c.order, c.article) if c.consistent else 0))
            continue
        row, claim, problem, matches = entry
        issues = [problem] if problem else []
        if not row.operation_date:
            issues.append("Нет даты операции. В итог за выбранные даты не входит.")
        if matches:
            issues.append("Совпадают сумма и номер заявки или заказа. Проверьте операции перед исправлением.")
        ids = sorted({oid for ids in matches for oid in ids if oid != row.id})
        href = "/?" + urlencode(dict(account_id=row.account_id, chat_id=row.chat_id,
                                     report_id=row.report_id, operation_id=row.id))
        items.append(dict(operation_id=row.id, report_id=row.report_id, account_id=row.account_id,
                          article=row.article, day=row.operation_date.isoformat() if row.operation_date else None,
                          type_label=OPERATION_LABELS[row.operation_type], amount_kopecks=row.amount_kopecks,
                          request_number=row.return_request_number, claim_href=claim.href if claim else None,
                          href=href, issues=issues, related_ids=ids[:20], related_count=len(ids),
                          history_count=history_count(row.account_id, (claim.order if claim else None) or row.order_rid,
                                                      row.article or (claim.article if claim else None)) if not problem else 0))
    focus = next(_history_items(db, [focused], claims, operations)) if focused else None
    return dict(focused_return=focus, totals=totals, channels=list(channels.values()), group=group, page=page, page_size=page_size,
                products=sorted(products.values(), key=lambda p: (-p["amount_kopecks"], -p["wb_history_count"], p["account_id"], p["article"] or "")),
                total=len(selected), items=items)


@router.get("/api/analytics/finance")
@cached_endpoint("analytics_finance", stale=True)
def finance_page(db: DbSession, account_id: str = "all", period: Period = "all", anchor: date | None = None,
                 date_from: date | None = None, date_to: date | None = None, operation_type: str = "",
                 sale_id: Annotated[str, Query(max_length=180)] = "",
                 article: Annotated[str, Query(max_length=80)] = "", group: Group = "all",
                 page: Annotated[int, Query(ge=1)] = 1, page_size: Annotated[int, Query(ge=1, le=200)] = 20):
    return finance_analytics(db, account_id, period, anchor, date_from, date_to, operation_type, article,
                             group, page, page_size, sale_id=sale_id)
