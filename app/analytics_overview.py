"""Cabinet metrics with drill-down over the same saved WB records."""
from __future__ import annotations

import json
import zlib
from heapq import nlargest
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Annotated, Literal
from urllib.parse import urlencode

from fastapi import Depends, HTTPException
from sqlalchemy import select

from .case_services import explicitly_unpublished

from .models import Account, OfficialOrderFeedSnapshot, ReturnSnapshot
from .question_repository import QuestionSnapshot
from .analytics_calendar import business_day as _day, in_period, MOSCOW
from .buyout_cohort import buyout_cohort
from .report_periods import period_parameters
from .return_events import history_href, return_events
from .return_links import matches_article, resolved_claim_orders
from .return_workspace import claim_fields
from .review_answer_evidence import review_answer_state
from .review_f12 import f12_projection, review_raw


@dataclass(frozen=True)
class Window:
    start: date | None
    end: date | None

    def contains(self, day):
        return in_period(day, self.start, self.end)


def overview_window(period: Literal["all", "day", "week", "month", "custom"] = "all", anchor: date | None = None,
                    date_from: date | None = None, date_to: date | None = None):
    if period == "all":
        return Window(None, None)
    span = period_parameters("all", period, anchor, date_from, date_to, "", "")
    return Window(span.start, span.end)


SelectedWindow = Annotated[Window, Depends(overview_window)]


@dataclass
class Record:
    account: str
    source_id: str
    day: date | None
    article: str | None
    kind: str
    tags: tuple
    detail: str = ""
    rating: int | None = None
    return_evidence: str | None = None

    def display(self, accounts):
        if self.kind == "buyouts":
            return {"source_id": self.source_id, "account": accounts[self.account], "date": self.day,
                    "article": self.article, "detail": self.detail, "href": None}
        if self.kind == "history_returns":
            return {"source_id": self.source_id, "account": accounts[self.account], "date": self.day,
                    "article": self.article, "detail": self.detail, "href": history_href(self.account, self.source_id)}
        target, field = {
            "reviews": ("reviews", "feedback_id"), "review_supplements": ("reviews", "feedback_id"), "questions": ("questions", "question_id"),
            "claims": ("returns", "request_number"), "orders": ("orders", "srid"),
        }[self.kind]
        return {"source_id": self.source_id, "account": accounts[self.account], "date": self.day,
                "article": self.article, "detail": self.detail,
                "href": "/workspace?" + urlencode({"section": target, "account_id": self.account, field: self.source_id})}


def _complaint(row, seller):
    node = review_raw(review_raw(seller.get("supplierComplaints")).get("feedbackComplaint"))
    value = str(node.get("status") or "").strip().casefold()
    if value in ("", "none", "null", "unknown"):
        if row.status_explicit and row.status_code == "complaint_approved":
            return "approved"
        return None
    return {"approved": "approved", "accepted": "approved", "одобрена": "approved",
            "rejected": "rejected", "declined": "rejected", "отклонена": "rejected",
            "review": "pending", "pending": "pending", "на рассмотрении": "pending"}.get(value, "other")


def _packed_reviews(db, account):
    """Cache compact blocks instead of one live object per archived review."""
    from itertools import islice
    stream = _review_records(db, [account])
    while rows := list(islice(stream, 1024)):
        plain = [(r.source_id, r.day.toordinal() if r.day else None, r.article,
                  r.kind, r.tags, r.detail, r.rating) for r in rows]
        yield zlib.compress(json.dumps(plain, ensure_ascii=False).encode(), 1)


def _reviews(db, accounts):
    from .response_cache import get_or_compute
    from .review_units import REVIEW_CACHE_SECONDS, review_revision
    for account in accounts:
        blocks = get_or_compute(db, ("overview_reviews", account), [account],
                                lambda account=account: tuple(_packed_reviews(db, account)),
                                ttl=REVIEW_CACHE_SECONDS, current=review_revision(db, account))
        for block in blocks:
            for fid, day, article, kind, tags, note, rating in json.loads(zlib.decompress(block)):
                yield Record(account, fid, date.fromordinal(day) if day else None,
                             article, kind, tuple(tags), note, rating)


def _review_records(db, accounts):
    from .review_units import review_units
    for original, row, supplement in review_units(db, accounts, lightweight=True):
        if supplement is not None:
            yield Record(row.account_id, row.feedback_id, _day(row.review_created_at), row.nm_id,
                         "review_supplements", ("review_supplements",), "Подтверждённое дополнение отзыва")
        raw = review_raw(row.raw_json)
        seller = f12_projection(raw, legacy_observed_at=row.last_seen_at) or {}
        state = review_answer_state(row, raw)
        tags = ["reviews", "review_" + state]
        rating = row.rating if row.rating in range(1, 6) else None
        if rating is not None:
            tags.extend(("rated", f"stars_{rating}"))
        removed = row.status_explicit and (row.status_code in ("deleted_by_user", "unpublished")
                                           or explicitly_unpublished(row.status_raw))
        if removed:
            tags.append("removed")
        if not removed and (row.status_explicit and row.status_code == "temporarily_hidden"
                or review_raw(seller.get("feedbackInfo")).get("isHidden") is True and row.status_code != "visible"):
            tags.append("hidden")
        complaint = _complaint(row, seller)
        if complaint is None and supplement is not None:
            original_raw = review_raw(original.raw_json)
            original_seller = f12_projection(original_raw, legacy_observed_at=original.last_seen_at) or {}
            complaint = _complaint(original, original_seller)
        if complaint:
            tags.extend(("complaints", "complaint_" + complaint))
        note = {"answered": "Есть ответ", "unanswered": "Подтверждённо без ответа",
                "rating_only": "Только оценка без ответа", "unknown": "Ответ не определён"}[state]
        if rating:
            note = f"{rating} ★ · {note}"
        yield Record(original.account_id, original.feedback_id, _day(original.review_created_at),
                     row.nm_id or original.nm_id, "reviews", tuple(tags), note, rating)


def _questions(db, accounts):
    from .question_answer_evidence import answer_state_sql
    rows = db.execute(select(
        QuestionSnapshot.account_id, QuestionSnapshot.question_id, QuestionSnapshot.question_created_at,
        QuestionSnapshot.nm_id, answer_state_sql(),
    ).where(QuestionSnapshot.account_id.in_(accounts)).execution_options(yield_per=512))
    for account, source_id, stamp, article, answered in rows:
        tag = "question_" + answered
        yield Record(account, source_id, _day(stamp), article, "questions", ("questions", tag),
                     {"answered": "Есть ответ", "unanswered": "Подтверждённо без ответа", "unknown": "Ответ не определён"}[answered])


def _returns_orders(db, accounts):
    claims = db.scalars(select(ReturnSnapshot).where(ReturnSnapshot.account_id.in_(accounts))).all()
    resolved, _ = resolved_claim_orders(db, claims)
    for claim, raw, article, rid in resolved:
        fields = claim_fields(claim, raw, review_raw(claim.raw_json))
        decision = fields["decision_label"]
        tag = {"Одобрена": "claim_approved", "Отклонена": "claim_rejected"}.get(decision, "claim_no_decision")
        reason = fields["reason"] or (f'Код причины WB {fields["reason_code"]}' if fields["reason_code"] else None)
        detail = " · ".join(filter(None, (decision or fields["status"], reason)))
        yield Record(claim.account_id, claim.request_number, _day(fields["created_at"]), article, "claims", ("claims", tag), detail)
    events = list(return_events(db, accounts))
    yield from history_records(events)
    yield from order_records(db, accounts, resolved, events)
    for row in buyout_cohort(db, accounts):
        tags = ("buyouts", "buyouts_returned") if row.evidence else ("buyouts",)
        detail = row.evidence or "Связанный возврат не подтверждён"
        if row.reports:
            detail += " · Отчёт WB: " + ", ".join(row.reports)
        yield Record(row.account, row.rid, row.day, row.article, "buyouts", tags, detail)


def history_records(events):
    for event in events:
        yield Record(event.account_id, event.sale_id, event.day, event.nm_id, "history_returns",
                     ("history_returns",), "Возврат в отчёте WB по дате события")


def order_records(db, accounts, resolved, events=None):
    """One official order position per cabinet/SRID, regardless of claim count or chat cards."""
    linked_articles = defaultdict(set)
    for claim, _, article, rid in resolved:
        if rid:
            linked_articles[claim.account_id, rid].add(article)
    if events is None:
        events = return_events(db, accounts)
    returned = {(r.account_id, r.rid, r.nm_id) for r in events if r.rid and r.rid.strip() and r.nm_id and r.nm_id.strip()}
    rows = db.execute(select(OfficialOrderFeedSnapshot.account_id, OfficialOrderFeedSnapshot.srid,
        OfficialOrderFeedSnapshot.created_at_wb, OfficialOrderFeedSnapshot.nm_id, OfficialOrderFeedSnapshot.status).where(
        OfficialOrderFeedSnapshot.account_id.in_(accounts)))
    for account, srid, stamp, article, status in rows:
        linked = any(matches_article(item, article) for item in linked_articles.get((account, srid), ()))
        tags = ("orders", "orders_with_claim") if linked else ("orders",)
        evidence = []
        if status in ("return", "returnDefective"):
            evidence.append("Статус возврата в ленте WB")
        if (account, srid, article) in returned:
            evidence.append("Совпадение с историей возвратов WB")
        if evidence:
            tags += ("orders_returned",)
        detail = "Есть связанная заявка" if linked else "Связанная заявка не найдена"
        yield Record(account, srid, _day(stamp), article, "orders", tags, " · ".join([*evidence, detail]),
                     return_evidence=" · ".join(evidence) or None)


# Ratios show the numerator's records. The denominator is also available as a metric.
RATIOS = {
    "return_rate_pct": ("buyouts_returned", ("buyouts",)),
    "answer_pct": ("review_answered", ("reviews",)),
    "unanswered_pct": ("review_unanswered", ("reviews",)),
    "question_pct": ("question_answered", ("questions",)),
    "approval_pct": ("complaint_approved", ("complaint_approved", "complaint_rejected")),
    "returned_orders_pct": ("orders_returned", ("orders",)),
    "orders_claim_pct": ("orders_with_claim", ("orders",)),
}
BASE_KEYS = {
    "reviews": ("reviews", "review_supplements", "rated", "review_answered", "review_unanswered", "review_rating_only",
                "review_unknown", "hidden", "removed",
                *(f"stars_{n}" for n in range(1, 6))),
    "questions": ("questions", "question_answered", "question_unanswered", "question_unknown"),
    "complaints": ("complaints", "complaint_approved", "complaint_rejected", "complaint_pending", "complaint_other"),
    "claims": ("claims", "claim_approved", "claim_rejected", "claim_no_decision", "orders", "orders_with_claim",
               "orders_returned", "history_returns", "buyouts", "buyouts_returned"),
}
ALLOWED = {metric for keys in BASE_KEYS.values() for metric in keys} | set(RATIOS) | {"average"}


def _values(counts):
    values = {key: counts[key] for keys in BASE_KEYS.values() for key in keys}
    for key, (numerator, denominators) in RATIOS.items():
        total = sum(counts[den] for den in denominators)
        # Mixed cohorts keep their full denominator. No evidence is not a measured zero.
        unavailable = key in ("answer_pct", "unanswered_pct") and total == counts["review_unknown"]
        values[key] = round(100 * counts[numerator] / total, 2 if key == "return_rate_pct" else 1) if total and not unavailable else None
    values["average"] = round(counts["star_sum"] / counts["rated"], 2) if counts["rated"] else None
    return values


def _facts(db, accounts, metric=None):
    if metric is None or metric in BASE_KEYS["reviews"] + BASE_KEYS["complaints"]:
        yield from _reviews(db, accounts)
    if metric is None or metric in BASE_KEYS["questions"]:
        yield from _questions(db, accounts)
    if metric is None or metric in BASE_KEYS["claims"]:
        yield from _returns_orders(db, accounts)


def overview(db, accounts, window):
    from .staff_analytics import staff_metrics

    total, undated, days = Counter(), Counter(), defaultdict(Counter)
    for fact in _facts(db, accounts):
        if fact.day is None:
            undated[fact.kind] += 1
        if not window.contains(fact.day):
            continue
        total.update(fact.tags)
        total["star_sum"] += fact.rating or 0
        if fact.day:
            days[fact.day].update(fact.tags)
            days[fact.day]["star_sum"] += fact.rating or 0
    start = window.start or min(days, default=None)
    end = window.end or max(days, default=None)
    span = (end - start).days if start and end else 0
    unit = "day" if span < 32 else "week" if span < 140 else "month" if span < 1100 else "year"
    buckets = defaultdict(Counter)
    for day, counters in days.items():
        day = (day - timedelta(days=day.weekday()) if unit == "week" else
               day.replace(day=1) if unit == "month" else day.replace(month=1, day=1) if unit == "year" else day)
        buckets[day].update(counters)
    chat = staff_metrics(db, accounts, window.start, window.end, kind="chat", page_size=1)
    return {"date_from": window.start, "date_to": window.end, "as_of": datetime.now(MOSCOW).isoformat(),
            "values": _values(total), "undated": undated,
            "interval": unit, "timeline": [{"date": day, "values": _values(buckets[day])} for day in sorted(buckets)],
            "chats": {"processed": chat["totals"]["chat"], **chat["coverage"]}}


def overview_records(db, accounts, window, metric, page, page_size):
    if metric not in ALLOWED:
        raise HTTPException(422, "Неизвестный показатель")
    key = RATIOS[metric][0] if metric in RATIOS else "rated" if metric == "average" else metric
    labels = dict(db.execute(select(Account.id, Account.name).where(Account.id.in_(accounts))).all())
    offset = (page - 1) * page_size
    total = 0

    def matching():
        nonlocal total
        for fact in _facts(db, accounts, key):
            if key in fact.tags and window.contains(fact.day):
                total += 1
                yield fact

    matched = nlargest(offset + page_size, matching(), key=lambda f: (f.day or date.min, f.account, f.source_id))
    return {"total": total, "page": page, "page_size": page_size,
            "items": [f.display(labels) for f in matched[offset:offset+page_size]]}
