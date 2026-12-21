"""Reconcile local product, claim and expense facts by cabinet and business date."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Literal
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import select

from .seller_metrics_summary import seller_metrics_summary
from .config import get_settings
from .response_cache import cached_endpoint
from .account_registry import analytics_account_ids
from .models import (
    Account, Chat, ManagerReport, ManagerReportOperation, NegativeReviewClassification,
    ProductSnapshot, ReturnSnapshot,
)
from .negative_feedback import _catalog, _codes
from .report_filters import report_article
from .report_operations import OPERATION_LABELS, RETURN_TYPES
from .analytics_calendar import business_day as _day
from .report_periods import period_parameters
from .reporting import DbSession
from .report_statistics import review_event_units
from .analytics_overview import order_records
from .buyout_cohort import buyout_cohort, SCOPE as BUYOUT_SCOPE
from .return_events import history_href, return_events
from .return_links import confirmed_return_chats, matches_article, order_chat_agrees, resolved_claim_orders
from .return_workspace import CREATED, _claim_date, _label, _scalar, claim_status_label, claim_reason_label
from .review_catalog import product_fields
from .review_f12 import f12_projection, review_raw


router = APIRouter()
Period = Literal["all", "day", "week", "month", "custom"]
Kind = Literal["all", "review", "negative", "claim", "order", "buyout", "history", "report", "operation"]
KINDS = {"buyout": "Подтверждённый выкуп WB", "history": "Возврат из истории WB", "order": "Заказ WB", "review": "Отзыв", "negative": "Поступивший негатив", "claim": "Заявка на возврат",
         "report": "Отчёт сотрудника", "operation": "Фактическая операция"}
UNAVAILABLE = {
    "return_rate_pct": BUYOUT_SCOPE,
}


def _text(value):
    return (value.strip() or None) if isinstance(value, str) else None


def _fold(value):
    return " ".join(value.casefold().split()) if value else None


def _pct(amount, total):
    return round(100 * amount / total, 2) if total else None


@dataclass(slots=True)
class Fact:
    kind: str
    account: str
    article: str | None
    day: date | None
    ids: dict
    category: str | None = None
    name: str | None = None
    amount: int = 0
    code: str | None = None
    status: str | None = None
    rating: int | None = None
    reason: str | None = None
    reason_label: str | None = None
    additional: tuple = ()
    order_link: str | None = None
    return_evidence: str | None = None

    def source(self):
        if self.kind == "buyout":
            href = None
        elif self.kind == "history":
            href = history_href(self.account, self.ids["sale_id"])
        elif self.kind in ("operation", "report"):
            href = "/?" + urlencode({"account_id": self.account, **self.ids})
        else:
            section = {"claim": "returns", "order": "orders"}.get(self.kind, "reviews")
            href = "/workspace?" + urlencode({"section": section, "account_id": self.account, **self.ids})
        return {"kind": self.kind, "account_id": self.account, "article": self.article, "category": self.category,
                "day": self.day, "type_label": OPERATION_LABELS.get(self.code, KINDS[self.kind]),
                "amount_kopecks": self.amount if self.kind == "operation" else None, "href": href, **self.ids,
                **({"has_claim": self.status == "linked", "returned": bool(self.return_evidence),
                    "return_evidence": self.return_evidence} if self.kind == "order" else {}),
                **({"returned": bool(self.return_evidence), "return_evidence": self.return_evidence,
                    "report_ids": list(self.additional)} if self.kind == "buyout" else {}),
                **({"order_link": self.order_link} if self.kind == "claim" else {})}


def _review_facts(db, accounts):
    reasons = {(r.account_id, r.feedback_id): r for r in db.scalars(select(NegativeReviewClassification).where(
        NegativeReviewClassification.account_id.in_(accounts)))}
    for original, row, supplement, events in review_event_units(db, accounts):
        raw = review_raw(row.raw_json)
        seller = (f12_projection(raw) or {}).get("productInfo") or {}
        product = raw.get("productDetails")
        product = product if isinstance(product, dict) else {}
        classification = reasons.get((row.account_id, row.feedback_id)) or reasons.get((original.account_id, original.feedback_id))
        category = (_text(seller.get("category") if isinstance(seller, dict) else None)
                    or _text(product.get("subjectName")) or (_text(classification.category_key) if classification else None))
        name = product_fields(raw, {})["product_name"]
        # WB may omit stable product metadata from a confirmed supplement.
        # Keep facts from its original; current rating/content never fall back.
        if supplement is not None and (not name or not category):
            original_raw = review_raw(original.raw_json)
            original_seller = (f12_projection(original_raw) or {}).get("productInfo") or {}
            original_product = original_raw.get("productDetails")
            original_product = original_product if isinstance(original_product, dict) else {}
            name = name or product_fields(original_raw, {})["product_name"]
            category = category or (_text(original_seller.get("category") if isinstance(original_seller, dict) else None)
                                    or _text(original_product.get("subjectName")))
        article = row.nm_id or original.nm_id
        keys = {"feedback_id": original.feedback_id}
        yield Fact("review", row.account_id, article, _day(original.review_created_at), keys,
                   category, name, rating=row.rating)
        if events:
            # Unknown original date must not become a fabricated dated arrival.
            first_negative = min(events, key=lambda event: _day(event.negative_at) or date.min)
            codes = set(_codes(classification))
            primary = classification.primary_reason_code if classification and classification.primary_reason_code in codes else None
            yield Fact("negative", row.account_id, article, _day(first_negative.negative_at), keys, category, name,
                       reason=primary, additional=tuple(sorted(codes - {primary})))


def _claim_facts(db, accounts):
    claims = db.scalars(select(ReturnSnapshot).where(ReturnSnapshot.account_id.in_(accounts))).all()
    resolved, orders = resolved_claim_orders(db, claims)
    keys = {(row.account_id, rid) for row, _, _, rid in resolved if rid}
    chats = confirmed_return_chats(db, keys, orders)
    official = {}
    events = list(return_events(db, accounts))
    for event in events:
        yield Fact("history", event.account_id, event.nm_id, event.day, {"sale_id": event.sale_id})
    for record in order_records(db, accounts, resolved, events):
        if (record.account, record.source_id) in keys:
            official[record.account, record.source_id] = record.article
        yield Fact("order", record.account, record.article, record.day, {"srid": record.source_id},
                   status="linked" if "orders_with_claim" in record.tags else None, return_evidence=record.return_evidence)
    for row, raw, article, rid in resolved:
        key = (row.account_id, rid)
        link = "unconfirmed"
        if key in official and matches_article(article, official[key]):
            link = "feed"
        elif key in chats and order_chat_agrees(chats[key], orders.get(key), rid, article):
            link = "chat"
        original = review_raw(row.raw_json)
        stamp = _claim_date(raw, original, CREATED, row.source)
        label = claim_reason_label(row, raw, original)
        code = _scalar(raw, "userReasonID", "user_reason_id")
        yield Fact("claim", row.account_id, article, _day(stamp), {"request_number": row.request_number},
                   name=_label(raw, "imtName", "imt_name", "productName", "product_name", "title"),
                   order_link=link, status=claim_status_label(row, original), reason=code or _fold(label),
                   reason_label=label or (f"Код причины WB {code}" if code else None))


def _report_facts(db, accounts):
    report, op = ManagerReport, ManagerReportOperation
    base = select(report.account_id, report_article(), report.product_name, report.id, report.chat_id).join_from(
        report, Chat, (Chat.id == report.chat_id) & (Chat.account_id == report.account_id)
    ).where(report.account_id.in_(accounts))
    base = base.where(report.excluded_from_statistics.is_(False))
    if not get_settings().demo_mode:
        base = base.where(Chat.is_demo.is_(False))
    for account, article, name, report_id, chat_id, day in db.execute(base.add_columns(report.report_date)):
        yield Fact("report", account, article, day, {"report_id": report_id, "chat_id": chat_id}, name=name)
    transactions = base.add_columns(op.id, op.operation_date, op.operation_type, op.amount_kopecks).join_from(
        report, op, (op.report_id == report.id) & (op.account_id == report.account_id)
    ).where(op.voided_at.is_(None))
    for account, article, name, report_id, chat_id, op_id, day, code, amount in db.execute(transactions):
        yield Fact("operation", account, article, day, {"report_id": report_id, "chat_id": chat_id, "operation_id": op_id},
                   name=name, amount=amount, code=code)


def _assign_products(db, accounts, facts):
    """Prefer the cabinet's saved SKU card. Conflicting secondary categories remain unknown."""
    cards = {}
    for account, article, blob in db.execute(select(
            ProductSnapshot.account_id, ProductSnapshot.nm_id, ProductSnapshot.card_json,
    ).where(ProductSnapshot.account_id.in_(accounts))):
        card = review_raw(blob)
        if card.get("nm_id") is None or str(card["nm_id"]) == article:
            cards[account, article] = (_text(card.get("subject")), product_fields({}, card)["product_name"])
    categories, names = defaultdict(dict), defaultdict(set)
    for fact in facts:
        if fact.article:
            key = (fact.account, fact.article)
            if fact.category:
                categories[key][_fold(fact.category)] = fact.category
            if fact.name:
                names[key].add(fact.name)
    for fact in facts:
        if fact.article:
            key = (fact.account, fact.article)
            category, name = cards.get(key, (None, None))
            fact.category = category or (next(iter(categories[key].values())) if len(categories[key]) == 1 else None)
            fact.name = name or (next(iter(names[key])) if len(names[key]) == 1 else None)


@dataclass
class Metrics:
    counts: Counter = field(default_factory=Counter)
    ratings: Counter = field(default_factory=Counter)
    amounts: Counter = field(default_factory=Counter)
    operations: Counter = field(default_factory=Counter)

    def add(self, fact):
        self.counts[fact.kind] += 1
        if fact.kind == "review" and type(fact.rating) is int and 1 <= fact.rating <= 5:
            self.ratings[fact.rating] += 1
        elif fact.kind == "buyout":
            self.counts["buyouts_returned"] += int(bool(fact.return_evidence))
        elif fact.kind == "order":
            self.counts["orders_returned"] += int(bool(fact.return_evidence))
            self.counts["orders_with_claim"] += int(fact.status == "linked")
        elif fact.kind == "claim":
            self.counts[fact.status] += 1
            self.counts["claim_" + fact.order_link] += 1
            if not fact.reason:
                self.counts["unknown_claim_reason"] += 1
        elif fact.kind == "operation":
            self.amounts[fact.code] += fact.amount
            self.operations[fact.code] += 1

    def display(self, whole):
        count = self.counts
        amount = sum(self.amounts.values())
        rated = sum(self.ratings.values())
        return {"reviews": count["review"], "rated_reviews": rated,
                "negative_reviews": count["negative"], "reports": count["report"],
                "orders": count["order"], "orders_with_claim": count["orders_with_claim"],
                "orders_returned": count["orders_returned"], "history_returns": count["history"],
                "returned_orders_pct": round(100 * count["orders_returned"] / count["order"], 1) if count["order"] else None,
                "orders_claim_pct": round(100 * count["orders_with_claim"] / count["order"], 1) if count["order"] else None,
                "claims_by_order_link": {key: count["claim_" + key] for key in ("feed", "chat", "unconfirmed")},
                "return_claims": count["claim"], "approved_claims": count["Одобрена"], "rejected_claims": count["Отклонена"],
                "pending_claims": count["На рассмотрении"] + count["Ожидает решения"],
                "claims_with_unknown_status": count[None], "claims_with_unknown_reason": count["unknown_claim_reason"],
                "operations": count["operation"], "amount_kopecks": amount,
                "refund_amount_kopecks": sum(self.amounts[k] for k in RETURN_TYPES),
                "expense_amount_kopecks": sum(v for k, v in self.amounts.items() if k not in RETURN_TYPES),
                "expense_share_pct": _pct(amount, sum(whole.amounts.values())),
                "negative_share_pct": _pct(count["negative"], whole.counts["negative"]),
                "rating_counts": {i: self.ratings[i] for i in range(1, 6)},
                "average_rating": round(sum(k * v for k, v in self.ratings.items()) / rated, 2) if rated else None,
                "net_loss_kopecks": None, "buyouts": count["buyout"],
                "buyouts_returned": count["buyouts_returned"],
                "return_rate_pct": _pct(count["buyouts_returned"], count["buyout"])}


def _counter_rows(counter, labels, total):
    return [{"code": key, "label": labels.get(key, key), "count": n, "share_pct": _pct(n, total)}
            for key, n in sorted(counter.items(), key=lambda pair: (-pair[1], pair[0]))]


def _cabinet_facts(db, selected):
    # Category and title conflicts are scoped to (account, article).
    # Resolve them with just one cabinet in memory at a time.
    for account in selected:
        accounts = [account]
        facts = [*_review_facts(db, accounts), *_claim_facts(db, accounts), *_report_facts(db, accounts)]
        facts.extend(Fact("buyout", row.account, row.article, row.day, {"srid": row.rid},
                          name=row.name, category=row.category, return_evidence=row.evidence, additional=row.reports)
                     for row in buyout_cohort(db, accounts))
        _assign_products(db, accounts, facts)
        yield from facts
        del facts


@router.get("/api/analytics/products")
@cached_endpoint("analytics_products", stale=True)
def product_analytics(db: DbSession, account_id: str = "all", period: Period = "all", anchor: date | None = None,
                      date_from: date | None = None, date_to: date | None = None, category: str = "", article: str = "",
                      category_unknown: bool = False, article_unknown: bool = False, source_kind: Kind = "all",
                      page: int = Query(1, ge=1), page_size: int = Query(30, ge=1, le=200)):
    if (category.strip() and category_unknown) or (article.strip() and article_unknown):
        raise HTTPException(422, "Выберите значение или отсутствие значения")
    if period == "all":
        start = end = None
    else:
        span = period_parameters(account_id, period, anchor, date_from, date_to, "", "")
        start, end = span.start, span.end
    ids = analytics_account_ids(db, account_id)
    accounts = dict(db.execute(select(Account.id, Account.name).where(Account.id.in_(ids))).all())
    selected_category, selected_article = _fold(category), article.strip()
    total = Metrics()
    by_account = {key: Metrics() for key in accounts}
    by_category, by_product, by_day = defaultdict(Metrics), defaultdict(Metrics), defaultdict(Metrics)
    primary, additional, claim_reasons, undated = Counter(), Counter(), Counter(), Counter()
    classified = 0
    reason_labels = {r["code"]: r["label"] for r in _catalog(db)}
    return_labels, category_labels, product_names = {}, {}, {}
    from heapq import heappush, heapreplace
    offset = (page - 1) * page_size
    keep = offset + page_size
    source_total = 0
    sources = []
    for fact in _cabinet_facts(db, accounts):
        category_key = _fold(fact.category)
        if ((category_unknown and category_key is not None) or (selected_category and category_key != selected_category)
                or (article_unknown and fact.article) or (selected_article and fact.article != selected_article)):
            continue
        if fact.day is None:
            undated[fact.kind] += 1
        if start is not None and (fact.day is None or not start <= fact.day <= end):
            continue
        category_labels[fact.account, category_key] = fact.category
        product_key = (fact.account, category_key, fact.article)
        product_names[product_key] = fact.name
        groups = [total, by_account[fact.account], by_category[fact.account, category_key], by_product[product_key]]
        if fact.day:
            groups.append(by_day[fact.day])
        for group in groups:
            group.add(fact)
        if fact.kind == "negative":
            classified += int(bool(fact.reason or fact.additional))
            if fact.reason:
                primary[fact.reason] += 1
            additional.update(fact.additional)
        elif fact.kind == "claim" and fact.reason:
            claim_reasons[fact.reason] += 1
            if fact.reason_label and (fact.reason not in return_labels or not fact.reason_label.startswith("Код причины WB ")):
                return_labels[fact.reason] = fact.reason_label
        if source_kind in ("all", fact.kind):
            # Match the previous stable descending sort, including ties.
            rank = (fact.day or date.min, fact.account, fact.kind, tuple(fact.ids.values()), -source_total)
            source_total += 1
            if len(sources) < keep:
                heappush(sources, (rank, fact))
            elif rank > sources[0][0]:
                heapreplace(sources, (rank, fact))
    sources = [fact for _, fact in sorted(sources, reverse=True)]
    account_rows = [{"account_id": key, "account_name": accounts[key], **m.display(total)} for key, m in by_account.items()]
    category_rows = [{"account_id": acc, "account_name": accounts[acc], "category": category_labels[acc, cat],
                      **m.display(total)} for (acc, cat), m in by_category.items()]
    product_rows = [{"account_id": acc, "account_name": accounts[acc], "category": category_labels[acc, cat],
                     "article": sku, "product_name": product_names[acc, cat, sku], **m.display(total)}
                    for (acc, cat, sku), m in by_product.items()]
    sort_key = lambda r: (-r["negative_reviews"], -r["amount_kopecks"], r["account_name"],
                          r.get("category") or "", r.get("article") or "")
    return {
        "date_from": start, "date_to": end, "totals": total.display(total), "by_account": sorted(account_rows, key=sort_key),
        "by_category": sorted(category_rows, key=sort_key), "by_product": sorted(product_rows, key=sort_key),
        "by_day": [{"date": day, **by_day[day].display(total)} for day in sorted(by_day)],
        "expense_types": [{"code": k, "label": label, "count": total.operations[k], "amount_kopecks": total.amounts[k]}
                          for k, label in OPERATION_LABELS.items()],
        "negative_reasons": {"classified_reviews": classified,
                             "primary": _counter_rows(primary, reason_labels, total.counts["negative"]),
                             "additional": _counter_rows(additional, reason_labels, total.counts["negative"])},
        "return_reasons": _counter_rows(claim_reasons, return_labels, total.counts["claim"]),
        "undated": {("history_returns" if kind == "history" else kind): undated[kind] for kind in KINDS}, "unavailable": UNAVAILABLE,
        "sources": {"items": [f.source() for f in sources[offset:offset + page_size]], "total": source_total,
                    "page": page, "page_size": page_size, "has_more": offset + page_size < source_total},
        "seller_metrics": seller_metrics_summary(db, accounts, article=selected_article, category=selected_category,
                                                article_unknown=article_unknown, category_unknown=category_unknown,
                                                start=start, end=end),
        "scope": "Только сохранённые факты выбранных кабинетов. Отзывы относятся к дате публикации, негатив — к первому "
                 "подтверждённому событию по порогу кабинета, заявки — к созданию в WB, отчёты — к дате отчёта. "
                 "Заказы считаем по дате создания в официальной ленте WB. Возвращённую позицию считаем один раз "
                 "по статусу WB или совпадению кабинета, заказа и артикула с возвратом за любую дату. "
                 "Отдельно показываем историю возвратов по дате события. Заявки за любую дату учитываем один раз "
                 "на заказ при совпадении кабинета, номера заказа и отсутствии противоречий по артикулу. "
                 "Решения показывают текущее известное состояние заявок этого периода. Операции учтены по фактической "
                 "дате, без аннулированных. Даты со смещением пересчитаны на Москву. Неизвестные даты входят только в итог "
                 "за всё время. Доли сравнивают группу с суммой операций или числом негативных отзывов во всей выбранной "
                 "совокупности. Доли причин рассчитаны от всех негативных отзывов или заявок соответственно.",
    }
