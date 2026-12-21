"""Review evidence from the local WB repository. A manager supplies the exact link."""
from collections import defaultdict
from datetime import timezone
from urllib.parse import urlencode

from sqlalchemy import select
from sqlalchemy.orm import load_only

from .analytics_calendar import business_day
from .models import ManagerReport, ReviewSnapshot, ReviewVersion
from .negative_events import incoming_events
from .negative_feedback import threshold_at
from .report_filters import FINAL_REPORTED_NEGATIVE_RESULTS, REPORT_OUTCOME_LABELS
from .review_catalog import STATUS_LABELS


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _link(account, feedback):
    return "/workspace?" + urlencode(dict(section="reviews", account_id=account, feedback_id=feedback))


def _check(db, old, new, negative_at, end):
    if old is None or new is None:
        return "Укажите ID обоих отзывов, загруженных в этот кабинет."
    if old.id == new.id:
        return "Нужен другой ID отзыва."
    if not old.nm_id or old.nm_id != new.nm_id:
        return "Не подтверждено совпадение артикулов WB."
    if not negative_at or not new.review_created_at or _utc(new.review_created_at) <= _utc(negative_at):
        return "Нужна дата публикации WB после появления негатива."
    if end and (_utc(new.review_created_at) >= end or _utc(new.first_seen_at) >= end):
        return "На конец периода новый отзыв ещё не подтверждён."
    rating = new.rating
    if end and _utc(new.last_seen_at) >= end:
        rating = db.scalar(select(ReviewVersion.rating).where(
            ReviewVersion.review_id == new.id, ReviewVersion.captured_at < end,
        ).order_by(ReviewVersion.captured_at.desc(), ReviewVersion.id.desc()).limit(1))
    if rating is None or not threshold_at(db, new.account_id, new.review_created_at) < rating <= 5:
        return "Нет подтверждённой оценки выше порога негатива."
    if new.status_explicit and new.status_code != "visible" and (
            not end or not new.status_observed_at or _utc(new.status_observed_at) < end):
        return "Статус нового отзыва не подтверждает публикацию."
    return None


def _verified_at(db, old, new, end):
    """Earliest persisted positive observation; never infer it from publication.

    A repeatedly refreshed snapshot does not preserve when its rating changed.
    Such rows need a version, or a single first observation, to date the proof.
    """
    threshold = threshold_at(db, new.account_id, new.review_created_at)
    query = select(ReviewVersion.captured_at).where(
        ReviewVersion.review_id == new.id, ReviewVersion.rating > threshold,
        ReviewVersion.rating <= 5,
        (ReviewVersion.status.is_(None) | ReviewVersion.status.in_(("visible", STATUS_LABELS["visible"]))),
    )
    if end:
        query = query.where(ReviewVersion.captured_at < end)
    observed = db.scalar(query.order_by(ReviewVersion.captured_at).limit(1))
    if observed is None and _utc(new.first_seen_at) == _utc(new.last_seen_at):
        observed = new.first_seen_at
    if observed is None:
        return None
    stamp = max(_utc(observed), _utc(new.first_seen_at), _utc(old.first_seen_at), _utc(new.review_created_at))
    return stamp if end is None or stamp < end else None


def replacement_checks(db, accounts, states=None, end=None):
    # Resolve collisions across the whole cabinet, including reports outside
    # a date or employee filter. A draft never reserves a review.
    if not accounts:
        return {}
    states = states or {}
    r = ManagerReport
    query = select(r.id, r.account_id, r.status, r.negative_result, r.review_feedback_id,
                   r.replacement_feedback_id, r.updated_at).where(r.account_id.in_(accounts))
    if not end:
        query = query.where(r.negative_result == "generated")
    pairs = {}
    for rid, account, status, result, original, replacement, updated in db.execute(query):
        state = states.get(rid, {}) if end else {}
        if state.get("negative_result", result) != "generated":
            continue
        if end and not state and updated and _utc(updated) >= end:
            continue
        pairs[rid] = (account, state.get("status", status), state.get("review_feedback_id", original),
                      state.get("replacement_feedback_id", None if state else replacement))
    if not pairs:
        return {}
    ids = sorted({key for _, _, old, new in pairs.values() for key in (old, new) if key})
    reviews = {}
    m = ReviewSnapshot
    for i in range(0, len(ids), 400):
        batch = db.scalars(select(m).where(m.account_id.in_(accounts), m.feedback_id.in_(ids[i:i+400]))
                           .options(load_only(m.id, m.account_id, m.feedback_id, m.nm_id, m.rating,
                                              m.review_created_at, m.first_seen_at, m.last_seen_at,
                                              m.status_explicit, m.status_code, m.status_observed_at)))
        reviews.update({(row.account_id, row.feedback_id): row for row in batch})
    negative = {row.id: event.negative_at for row, event in incoming_events(db, list(reviews.values()), None, None)}
    checks = {}
    originals = defaultdict(set)
    for rid, (account, status, old_id, new_id) in pairs.items():
        old, new = reviews.get((account, old_id)), reviews.get((account, new_id))
        error = _check(db, old, new, negative.get(old.id) if old else None, end)
        verified_at = _verified_at(db, old, new, end) if not error else None
        if not error and status == "complete":
            originals[account, new_id].add(old_id)
        checks[rid] = dict(replacement_feedback_id=new_id, replacement_verified=not error,
                           replacement_verified_at=verified_at.isoformat() if verified_at else None,
                           replacement_href=_link(account, new_id) if new else None,
                           replacement_note=error or "В WB найден более поздний отзыв на тот же артикул.")
    for rid, (account, _, old_id, new_id) in pairs.items():
        if checks[rid]["replacement_verified"] and originals[account, new_id] - {old_id}:
            checks[rid].update(replacement_verified=False,
                               replacement_note="Этот ID указан для разных исходных отзывов. Проверьте связь.")
    return checks


def is_final(result, rid, checks):
    return result in FINAL_REPORTED_NEGATIVE_RESULTS or (
        result == "generated" and checks.get(rid, {}).get("replacement_verified", False))


def negative_page_data(events, reports, chosen, covered, checks, group, page, *, result_dates=False, page_size=20):
    by_id = {row.id: row for row in reports}
    selected = []
    for row, event in events:
        key = row.account_id, row.feedback_id
        outcome = chosen.get(key)
        if result_dates and event.negative_at is None:
            continue
        if result_dates and outcome and outcome[2][0] and event.negative_at is not None and _utc(event.negative_at) > outcome[2][1]:
            continue
        if ((group == "handled" and key not in chosen) or (group == "covered" and key not in covered)
                or (group == "remaining" and key in covered)):
            continue
        selected.append((row, event))
    def display_stamp(pair):
        row, event = pair
        fact = chosen.get((row.account_id, row.feedback_id))
        return (fact[2][1] if fact and fact[2][0] else None) if result_dates else event.negative_at
    selected.sort(key=lambda pair: (display_stamp(pair) is not None,
                  _utc(display_stamp(pair)) if display_stamp(pair) else None,
                  pair[0].account_id, pair[0].feedback_id), reverse=True)
    size = page_size
    items = []
    for row, event in selected[(page-1)*size:page*size]:
        key = row.account_id, row.feedback_id
        code, _, _, rid = chosen.get(key, (None, None, None, None))
        report = by_id.get(rid)
        day = business_day(display_stamp((row, event)))
        items.append(dict(account_id=row.account_id, feedback_id=row.feedback_id, article=row.nm_id,
                          day=day.isoformat() if day else None, rating=event.negative_rating,
                          threshold=event.applied_threshold, current_rating=row.rating,
                          wb_status=STATUS_LABELS.get(row.status_code) if row.status_explicit else None,
                          outcome_code=code, outcome_label=REPORT_OUTCOME_LABELS.get(code),
                          counts_as_final=key in covered, review_href=_link(*key),
                          report_href="/?" + urlencode(dict(account_id=row.account_id, chat_id=report.chat_id,
                                                             report_id=rid)) if report else None,
                          **(checks.get(rid, {}) if code == "generated" else {})))
    return dict(total=len(selected), page=page, page_size=size, items=items)
