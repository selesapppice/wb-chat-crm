"""Employee identity for dated report facts, separate from the editable name on the form."""
from __future__ import annotations

from collections import Counter
import json
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select

from .models import ManagerReportOperation, ManagerReportRevision, ReviewSnapshot, User
from .report_filters import REPORT_OUTCOME_LABELS
from .staff_work import _utc, confirmed_work


UNKNOWN = "Автор не установлен"
ATTRIBUTION_NOTE = (
    "Статус берём из истории на конец периода по Москве. Если исторической записи нет, показан текущий статус. "
    "Завершённый отчёт засчитывается тому, кто вручную его завершил, "
    "результат по отзыву — к последнему исполнителю по этому ID отзыва к концу периода. "
    "Участие засчитывается каждому ответившему из CRM один раз за чат. "
    "Правка комментария и повторная обработка не меняют исполнителя завершённого отчёта. "
    "Черновики показаны по автору документа, расходы — по автору записи операции."
)


def matches_employee(uid, label: str, original_name: str | None, search: str) -> bool:
    if not search:
        return True
    if search == UNKNOWN:
        return uid is None
    if search.startswith("#") and search[1:].isascii() and search[1:].isdecimal():
        return uid is not None and search == f"#{uid}"
    return search == label or search == original_name


class ReportAttribution:
    def __init__(self, db, accounts, through: date | None = None):
        end = None
        if through is not None and through < date.max:
            end = datetime.combine(through + timedelta(days=1), time.min, tzinfo=ZoneInfo("Europe/Moscow"))
            end = end.astimezone(timezone.utc)
        self.names = dict(db.execute(select(User.id, User.display_name)).all())
        self.duplicate_names = {name for name, n in Counter(self.names.values()).items() if n > 1}
        facts = confirmed_work(db, accounts, end=end, reports_only=True)
        self.outcomes = facts.report_outcomes
        self.outcome_order = {}
        seqs = [fact[4] for fact in self.outcomes.values()]
        for offset in range(0, len(seqs), 400):
            self.outcome_order.update((seq, _utc(stamp)) for seq, stamp in db.execute(
                select(ManagerReportRevision.id, ManagerReportRevision.created_at).where(
                    ManagerReportRevision.id.in_(seqs[offset:offset+400]))))
        self.completions = facts.completions
        self.report_states = facts.report_states
        self.replacement_checks = facts.replacement_checks
        self.actions = facts.report_actions
        self.has_cutoff = end is not None
        self.review_workers = {(account, source): event["employee_id"]
                               for (account, kind, source), event in facts.latest.items() if kind == "review"}
        op, rev = ManagerReportOperation, ManagerReportRevision
        creators = db.execute(select(op.id, rev.event, rev.actor_user_id, rev.changes_json).join_from(op, rev, (
            (rev.operation_id == op.id) & (rev.report_id == op.report_id) & (rev.account_id == op.account_id)
        )).where(op.account_id.in_(accounts), rev.event.in_(("operation_created", "legacy_operation_updated"))))
        self.operation_authors = {}
        for op_id, event, uid, changes in creators:
            if event == "legacy_operation_updated":
                # The older form writes this same event on both insert and edits.
                try:
                    diff = json.loads(changes)
                except (ValueError, TypeError):
                    continue
                field = diff.get("operation_type") if isinstance(diff, dict) else None
                if not isinstance(field, dict) or "before" not in field or field["before"] is not None or not field.get("after"):
                    continue
            if op_id in self.operation_authors and self.operation_authors[op_id] != uid:
                uid = None
            self.operation_authors[op_id] = uid if uid in self.names else None

    def name(self, uid):
        if uid not in self.names:
            return UNKNOWN
        name = self.names[uid]
        return f"{name} (№{uid})" if name in self.duplicate_names or name == UNKNOWN else name

    def matches(self, uid, search: str):
        return matches_employee(uid, self.name(uid), self.names.get(uid), search)

    def status(self, report):
        past = self.report_states.get(report.id, {}).get("status") if self.has_cutoff else None
        return past if past in ("draft", "complete") else report.status

    def period_work(self, start=None, employee="", article="", *, details=None):
        """Confirmed actions by date, separate from unique reports and payment totals."""
        since = (datetime.combine(start, time.min, tzinfo=ZoneInfo("Europe/Moscow"))
                 if start else None)
        counts = {"completed_later": 0, "follow_ups": 0}
        for action in self.actions:
            if (since and action.at < since) or (article and action.article != article):
                continue
            uid = action.actor_id if action.actor_id in self.names else None
            if not self.matches(uid, employee):
                continue
            counts[action.kind] += 1
            if details is not None:
                details.append((action, self.name(uid)))
        return counts

    def report_worker(self, report):
        if self.status(report) == "draft":
            return report.author_user_id if report.author_user_id in self.names else None
        event = self.completions.get(report.id)
        if event and (event["account_id"], event["chat_id"]) == (report.account_id, report.chat_id):
            uid = event["employee_id"]
            return uid if uid in self.names else None
        return None

    def outcome(self, report):
        fact = self.outcomes.get(report.id)
        if fact:
            account, feedback, result, at, sequence = fact
            uid = self.review_workers.get((account, feedback))
            check = self.replacement_checks.get(report.id, {})
            if result == "generated" and check.get("replacement_verified") and not check.get("replacement_verified_at"):
                return feedback, result, uid if uid in self.names else None, (0, at, sequence)
            return feedback, result, uid if uid in self.names else None, (1, at, sequence)
        # Keep old uncredited facts. If the history contains the report as of
        # the cutoff, a later change to today's row must not replace that state.
        state = self.report_states.get(report.id, {})
        feedback = state.get("review_feedback_id", report.review_feedback_id)
        result = state.get("negative_result", report.negative_result)
        if self.status(report) != "complete":
            result = None
        return feedback, result, None, (0, _utc(report.updated_at or report.created_at), report.id)

    def unique_outcomes(self, db, reports, saved_keys=None, *, key_map=None):
        chosen = {}
        orders = {}
        for report in reports:
            if self.status(report) != "complete":
                continue
            feedback, result, uid, rank = self.outcome(report)
            if not feedback or result not in REPORT_OUTCOME_LABELS:
                continue
            key = report.account_id, feedback
            if key_map:
                key = key_map.get(key, key)
            previous = chosen.get(key)
            # Observation of replacement proof can be later than a newer manual
            # result. It must not resurrect the older declared method.
            order = (1, self.outcome_order[rank[2]], rank[2]) if rank[2] in self.outcome_order and report.id in self.outcomes else rank
            if previous is None or order > orders[key]:
                chosen[key] = result, uid, rank, report.id
                orders[key] = order
        if saved_keys is None:
            saved_keys = set()
            keys = list(chosen)
            for offset in range(0, len(keys), 400):
                group = keys[offset:offset+400]
                saved_keys.update(db.execute(select(ReviewSnapshot.account_id, ReviewSnapshot.feedback_id).where(
                    ReviewSnapshot.account_id.in_({a for a, _ in group}),
                    ReviewSnapshot.feedback_id.in_({fid for _, fid in group}))).all())
        return {key: value for key, value in chosen.items() if key in saved_keys and value[0] != "unresolved"}

    def period_outcomes(self, db, reports, saved_keys, start=None, end=None, *, key_map=None):
        """Result dates come from immutable revisions, never report_date/updated_at.

        Choose the latest result at the cutoff before filtering the period, so
        an older method cannot be counted a second time after it was replaced.
        Legacy facts without a revision stay visible only in an all-time view.
        """
        from .analytics_calendar import business_day, in_period

        chosen = self.unique_outcomes(db, reports, saved_keys, key_map=key_map)
        unknown = sum(not value[2][0] for value in chosen.values())
        return ({key: value for key, value in chosen.items()
                 if (value[2][0] and in_period(business_day(value[2][1]), start, end))
                 or (not value[2][0] and start is None and end is None)}, unknown)

