"""Confirmed work on exact CRM entities; shared by employee analytics and report attribution."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timezone
from itertools import chain
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from sqlalchemy import String, cast, or_, select

from .models import (
    Chat, ManagerReport, ManagerReportRevision, Message, ReplyActionLog, ReviewRatingAssessment, ReviewSnapshot,
)
from .replacement_reviews import is_final, replacement_checks


OUTCOME_FIELDS = {"status", "negative_result", "review_feedback_id", "replacement_feedback_id"}
WORK_FIELDS = {"replacement_feedback_id", "status", "review_feedback_id", "negative_result", "comment", "return_channel",
               "return_phone", "return_request_number", "amount_kopecks"}


def _utc(stamp):
    return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)


def _within(stamp, start, end):
    return (start is None or stamp >= start) and (end is None or stamp < end)


def _window(query, column, start, end):
    if start is not None:
        query = query.where(column >= start)
    if end is not None:
        query = query.where(column < end)
    return query


def _item(account, kind, source_id, user, timestamp, evidence, *, chat_id=None, report_id=None):
    report_href = "/?" + urlencode({"account_id": account, "chat_id": chat_id, "report_id": report_id}) if report_id else None
    if kind == "chat":
        path = report_href or "/?" + urlencode({"account_id": account, "chat_id": chat_id})
    else:
        section, param = ("reviews", "feedback_id") if kind == "review" else ("questions", "question_id")
        path = "/workspace?" + urlencode({"section": section, "account_id": account, param: source_id})
    return {"account_id": account, "kind": kind, "source_id": source_id, "employee_id": user,
            "at": _utc(timestamp), "evidence": evidence, "href": path, "report_id": report_id, "report_href": report_href,
            "chat_id": chat_id}


def _reply_events(db, accounts, start, end, *, reports_only=False):
    q = select(Message.account_id, Chat.id, Chat.wb_chat_id, Message.actor_user_id, Message.occurred_at).join(
        Chat, (Chat.id == Message.chat_id) & (Chat.account_id == Message.account_id),
    ).where(Message.account_id.in_(accounts), Chat.is_demo.is_(False), Message.sender == "seller",
            Message.delivery_status == "sent", or_(Message.actor_user_id.is_not(None),
                Message.wb_event_id.like("local-" + Message.account_id + "-" + cast(Message.chat_id, String) + "-%")))
    excluded_chat = select(ManagerReport.id).where(
        ManagerReport.account_id == Chat.account_id, ManagerReport.chat_id == Chat.id,
        ManagerReport.excluded_from_statistics.is_(True),
    ).exists()
    q = q.where(~excluded_chat)
    if reports_only:
        q = q.where(select(ManagerReport.id).where(ManagerReport.account_id == Chat.account_id,
                    ManagerReport.chat_id == Chat.id).exists())
    for account, chat_id, source_id, user, stamp in db.execute(_window(q, Message.occurred_at, start, end)):
        yield _item(account, "chat", source_id, user, stamp, "Отправлено сообщение из CRM", chat_id=chat_id)
    q = select(ReplyActionLog).where(ReplyActionLog.account_id.in_(accounts), ReplyActionLog.status == "verified",
                                        ReplyActionLog.kind.in_(("review", "question")))
    if reports_only:
        # A report can change its linked review later. Its present foreign ID
        # cannot limit the answer evidence available for an earlier window.
        q = q.where(ReplyActionLog.kind == "review")
    for row in db.scalars(_window(q, ReplyActionLog.updated_at, start, end)):
        yield _item(row.account_id, row.kind, row.source_id, row.actor_user_id, row.updated_at,
                    "WB подтвердил отправленный ответ")


@dataclass(frozen=True)
class ReportAction:
    kind: str
    account_id: str
    report_id: int
    report_date: date
    article: str
    actor_id: int | None
    at: datetime


def _reported_review_dates(db, accounts, wanted, key_map, *, include_undated):
    """Match the first known negative across each confirmed review pair."""
    from .negative_events import _assess_missing

    wanted = wanted.union(alias for alias, original in key_map.items() if original in wanted)
    ids = list({fid for _, fid in wanted})
    known, negative_dates = set(), {}
    missing = []

    def observe(key, fact):
        if fact.negative_rating is None:
            return
        original = key_map.get(key, key)
        if fact.negative_at is None:
            # Unknown dates are included only without an end-of-period cutoff.
            # Do not silently substitute the supplement's date for one.
            if include_undated:
                negative_dates[original] = None
            return
        stamp = _utc(fact.negative_at)
        if original not in negative_dates or (negative_dates[original] is not None
                                               and stamp < negative_dates[original]):
            negative_dates[original] = stamp

    for offset in range(0, len(ids), 500):
        q = select(ReviewSnapshot.account_id, ReviewSnapshot.feedback_id, ReviewSnapshot.id,
                   ReviewSnapshot.rating, ReviewSnapshot.review_created_at, ReviewSnapshot.last_seen_at,
                   ReviewRatingAssessment.review_id, ReviewRatingAssessment.negative_at,
                   ReviewRatingAssessment.negative_rating).outerjoin(
            ReviewRatingAssessment, ReviewRatingAssessment.review_id == ReviewSnapshot.id,
        ).where(ReviewSnapshot.account_id.in_(accounts), ReviewSnapshot.feedback_id.in_(ids[offset:offset+500]))
        for row in db.execute(q):
            key = row.account_id, row.feedback_id
            if key not in wanted:
                continue
            known.add(key)
            if row.review_id is None:
                missing.append(row)
            else:
                observe(key, row)
    # Use the same read-only history reconstruction as the cabinet summary for
    # local imports whose assessment has not yet been persisted.
    for row, fact in _assess_missing(db, missing):
        observe((row.account_id, row.feedback_id), fact)
    return known, negative_dates


def _report_events(db, accounts, start, end, *, key_map=None):
    q = select(ManagerReportRevision, Chat.id, Chat.wb_chat_id, ManagerReport.report_date,
               ManagerReport.nm_id, Chat.article).join_from(ManagerReportRevision,
        ManagerReport, (ManagerReport.id == ManagerReportRevision.report_id)
        & (ManagerReport.account_id == ManagerReportRevision.account_id),
    ).join(Chat, (ManagerReport.chat_id == Chat.id) & (Chat.account_id == ManagerReport.account_id)).where(
        ManagerReport.account_id.in_(accounts), Chat.is_demo.is_(False),
        ManagerReport.excluded_from_statistics.is_(False),
        ManagerReportRevision.event.in_(("report_created", "legacy_baseline", "report_edited", "report_follow_up_completed")),
    )
    q = _window(q, ManagerReportRevision.created_at, None, end).order_by(
        ManagerReportRevision.report_id, ManagerReportRevision.created_at, ManagerReportRevision.id)
    states = {}
    events = []
    outcomes = {}
    outcome_actors = {}
    actions = []
    completed = {}
    moscow = ZoneInfo("Europe/Moscow")
    for revision, chat_id, wb_chat_id, day, nm_id, article in db.execute(q):
        rid = revision.report_id
        day = states.get(rid, {}).get("report_date", day)
        if revision.event == "report_follow_up_completed":
            stamp = _utc(revision.created_at)
            if _within(stamp, start, end):
                actions.append(ReportAction("follow_ups", revision.account_id, revision.report_id,
                                            day, nm_id or article or "", revision.actor_user_id, stamp))
                events.append(_item(revision.account_id, "chat", wb_chat_id, revision.actor_user_id, stamp,
                                    "Завершена повторная обработка чата", chat_id=chat_id, report_id=revision.report_id))
            continue
        try:
            diff = json.loads(revision.changes_json)
        except (ValueError, TypeError):
            continue
        if not isinstance(diff, dict):
            continue
        if revision.event == "legacy_baseline" and rid in states:
            continue
        state = states.setdefault(rid, {})
        previous = state.get("status")
        changes = {key: pair["after"] for key, pair in diff.items() if isinstance(pair, dict) and "after" in pair}
        if "report_date" in changes:
            try:
                day = state["report_date"] = date.fromisoformat(changes["report_date"])
            except (TypeError, ValueError):
                pass
        if revision.event in {"report_created", "legacy_baseline"}:
            # Null links are omitted from the initial diff. A later link must
            # not leak back into the earlier period when reading today's row.
            state.setdefault("review_feedback_id", None)
            state.setdefault("replacement_feedback_id", None)
        # Only these fields are needed to reconstruct a previously recorded outcome.
        state.update({k: changes[k] for k in OUTCOME_FIELDS if k in changes})
        if revision.event != "report_edited" or not WORK_FIELDS.intersection(changes):
            continue
        if state.get("status") != "complete":
            outcomes.pop(rid, None)
            completed.pop(rid, None)
            continue
        stamp = _utc(revision.created_at)
        account = revision.account_id
        if changes.get("status") == "complete" and (previous or diff["status"].get("before")) != "complete":
            # Saving an edit, replying later or closing a follow-up cannot transfer this result.
            completed[rid] = _item(account, "chat", wb_chat_id, revision.actor_user_id, stamp,
                                   "Сотрудник завершил отчёт", chat_id=chat_id, report_id=rid)
        feedback = state.get("review_feedback_id")
        if OUTCOME_FIELDS.intersection(changes):
            result = state.get("negative_result")
            if feedback and result:
                canonical = (key_map or {}).get((account, feedback), (account, feedback))[1]
                outcomes[rid] = (account, canonical, result, stamp, revision.id)
                outcome_actors[rid] = (revision.actor_user_id, chat_id)
            else:
                outcomes.pop(rid, None)
        if not _within(stamp, start, end):
            continue
        user = revision.actor_user_id
        if (changes.get("status") == "complete" and (previous or diff["status"].get("before")) == "draft"
                and day < stamp.astimezone(moscow).date()):
            actions.append(ReportAction("completed_later", account, rid, day, nm_id or article or "", user, stamp))
        events.append(_item(account, "chat", wb_chat_id, user, stamp, "Работа с завершённым отчётом по чату",
                            chat_id=chat_id, report_id=rid))
        if feedback and OUTCOME_FIELDS.intersection(changes):
            events.append(_item(account, "review", feedback, user, stamp, "Отзыв указан в завершённом отчёте",
                                chat_id=chat_id, report_id=rid))

    feedbacks = {(event["account_id"], event["source_id"]) for event in events if event["kind"] == "review"}
    feedbacks.update((account, feedback) for account, feedback, _, _, _ in outcomes.values() if feedback)
    saved, negative_dates = _reported_review_dates(
        db, accounts, feedbacks, key_map or {}, include_undated=end is None)
    events = [e for e in events if e["kind"] == "chat" or (e["account_id"], e["source_id"]) in saved]
    latest = {}
    checks = replacement_checks(db, accounts, states, end)
    declared_latest = {}
    for rid, (account, feedback, result, stamp, seq) in outcomes.items():
        key = account, feedback
        if key not in declared_latest or (stamp, seq) > declared_latest[key][:2]:
            declared_latest[key] = (stamp, seq, rid)
    for rid, (account, feedback, result, stamp, seq) in list(outcomes.items()):
        check = checks.get(rid, {})
        if result != "generated" or not check.get("replacement_verified_at"):
            continue
        proof_at = _utc(datetime.fromisoformat(check["replacement_verified_at"]))
        confirmed_at = max(stamp, proof_at)
        outcomes[rid] = (account, feedback, result, confirmed_at, seq)
        # A later WB observation confirms the earlier report without pretending
        # that the manager edited it again or moving its original action date.
        if (confirmed_at > stamp and _within(confirmed_at, start, end)
                and declared_latest[account, feedback][2] == rid):
            user, chat_id = outcome_actors[rid]
            events.append(_item(account, "review", feedback, user, confirmed_at,
                                "WB подтвердил новый отзыв, указанный в отчёте", chat_id=chat_id, report_id=rid))
    for rid, (account, feedback, result, stamp, seq) in outcomes.items():
        key = (account, feedback)
        if feedback and declared_latest[key][2] == rid:
            latest[key] = (stamp, seq, result, rid)
    covered = {(account, "review", fid) for (account, fid), (stamp, _, result, rid) in latest.items()
               if is_final(result, rid, checks) and _within(stamp, start, end)
               and (result != "generated" or checks.get(rid, {}).get("replacement_verified_at"))
               and negative_dates.get((account, fid)) is not None and negative_dates[account, fid] <= stamp}
    return events, covered, outcomes, states, actions, checks, {rid: item for rid, item in completed.items()
                                                       if _within(item["at"], start, end)}


@dataclass
class WorkFacts:
    latest: dict
    covered: set
    report_outcomes: dict
    worked_reports: set
    report_states: dict
    replacement_checks: dict
    report_actions: list[ReportAction]
    participations: dict
    completions: dict


def confirmed_work(db, accounts, start=None, end=None, *, reports_only=False):
    from .review_units import review_key_map
    key_map = review_key_map(db, accounts)
    filed, covered, outcomes, states, actions, checks, completions = _report_events(
        db, accounts, start, end, key_map=key_map)
    latest, participations = {}, {}
    for item in chain(_reply_events(db, accounts, start, end, reports_only=reports_only), filed):
        if item["kind"] == "review":
            canonical = key_map.get((item["account_id"], item["source_id"]))
            if canonical and canonical[1] != item["source_id"]:
                item = {**item, "original_source_id": item["source_id"], "source_id": canonical[1]}
        if not reports_only and item["kind"] == "chat" and item["report_id"] is None and item["employee_id"] is not None:
            actor_key = (item["account_id"], item["chat_id"], item["employee_id"])
            if actor_key not in participations or participations[actor_key]["at"] < item["at"]:
                participations[actor_key] = item.copy()
        key = (item["account_id"], item["kind"], item["source_id"])
        old = latest.get(key)
        if not old or item["at"] > old["at"]:
            latest[key] = item
        elif item["at"] == old["at"] and item["employee_id"] != old["employee_id"]:
            old.update(employee_id=None, evidence="Одновременные действия с разным авторством")
    worked_reports = {item["report_id"] for item in filed if item["kind"] == "chat"}
    return WorkFacts(latest, covered, outcomes, worked_reports, states, checks, actions, participations, completions)
