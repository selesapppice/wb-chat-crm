"""Separate product funnel rows; never add aggregates to individual order records."""
import json
from datetime import datetime, timezone
from sqlalchemy import select
from .models import Chat, ProductSnapshot, SellerProductDetail, SellerProductMetricsHistory
from .seller_product_details import _project
from .seller_product_metrics import normalise_metric
from .seller_daily_orders import daily_orders_summary


def seller_metrics_summary(db, accounts, *, article="", category="", article_unknown=False,
                           category_unknown=False, start=None, end=None):
    rows, unmatched, invalid = {}, set(), set()
    if article_unknown or not accounts:
        return {"rows": [], "unmatched_period": 0, "invalid_records": 0,
                "daily_orders": {"rows": [], "by_day": [], "invalid_records": 0}}
    wanted = set(db.execute(select(Chat.account_id, Chat.article).where(
        Chat.account_id.in_(accounts), Chat.is_demo.is_(False), Chat.article.is_not(None)).distinct()).all())
    cards = {}
    for account, nm, raw in db.execute(select(ProductSnapshot.account_id, ProductSnapshot.nm_id, ProductSnapshot.card_json)
                                      .where(ProductSnapshot.account_id.in_(accounts))):
        try:
            card = json.loads(raw or "{}")
            if isinstance(card, dict) and str(card.get("nm_id", nm)) == nm:
                cards[account,nm] = card
        except (TypeError, ValueError):
            pass
    saved = db.scalars(select(SellerProductDetail).where(SellerProductDetail.account_id.in_(accounts))).all()
    for entry in saved:
        if entry.kind in ("detail","catalog","prices"):
            try:
                card = _project(entry.kind, json.loads(entry.facts_json), entry.nm_id) or {}
                previous = cards.setdefault((entry.account_id,entry.nm_id), {})
                for dest, key in (("subject","subject"),("title","title")):
                    if not previous.get(dest) and card.get(key):
                        previous[dest] = card[key]
            except (TypeError, ValueError):
                continue
    products = {}
    for account, nm in wanted:
        if article and article != nm:
            continue
        card = cards.get((account, nm), {})
        subject = card.get("subject")
        subject = subject.strip() if isinstance(subject, str) else ""
        if (category_unknown and subject) or (category and " ".join(subject.casefold().split()) != category):
            continue
        products[account, nm] = {"account_id": account, "account_name": accounts[account], "article": nm,
                                "product_name": card.get("title"), "category": subject or None}
    candidates = [entry for entry in saved if entry.kind == "metrics"]
    if start is not None:
        candidates.extend(db.scalars(select(SellerProductMetricsHistory).where(
            SellerProductMetricsHistory.account_id.in_(accounts), SellerProductMetricsHistory.period_start==start,
            SellerProductMetricsHistory.period_end==end)).all())
    def stamp(entry):
        value = entry.observed_at or datetime.min
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
    for entry in sorted(candidates, key=stamp):
        account, nm = entry.account_id, entry.nm_id
        if (account,nm) not in wanted or (article and article != nm):
            continue
        card = cards.get((account,nm), {})
        subject = card.get("subject")
        subject = subject.strip() if isinstance(subject,str) else ""
        if (category_unknown and subject) or (category and " ".join(subject.casefold().split()) != category):
            continue
        try:
            projected = _project("metrics",json.loads(entry.facts_json),nm)
            data = normalise_metric("funnel",{"error":False,"data":projected["funnel"]})
        except (TypeError, ValueError, KeyError):
            invalid.add((account,nm))
            continue
        if start is not None and (data["start"] != start.isoformat() or data["end"] != end.isoformat()):
            unmatched.add((account,nm))
            continue
        rows[account,nm] = {"account_id":account,"account_name":accounts[account],"article":nm,
                     "product_name":card.get("title"),"category":subject or None,
                     "observed_at":entry.observed_at, **data}
    result = sorted(rows.values(),key=lambda row:(row["account_id"],int(row["article"])))
    return {"rows":result,"unmatched_period":len(unmatched - rows.keys()),"invalid_records":len(invalid),
            "daily_orders":daily_orders_summary(db, products, start=start, end=end)}
