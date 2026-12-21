"""Rating 2.0 Seller feedback F/G calculation, without browser or network code.

F is the number of unique Seller feedback records for one WB article. G is
the subset with a 1–5 valuation and no explicit rating exclusion. Both
answered and unanswered pages must be ingested to claim a complete result.

Only a hash of the fallback identity and the fields needed for calculation
are kept in memory. Buyer names and review text are never returned or saved.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import asdict, dataclass, field
from typing import Any


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def has_exclusion_value(value: Any) -> bool:
    """Match Rating 2.0: absence/empty values do not prove exclusion."""
    if value is None or value is False:
        return False
    return bool(value.strip()) if isinstance(value, str) else bool(value)


def logical_key(item: dict[str, Any], nm_id: str) -> str:
    """Prefer RID, then feedback ID, then a one-way fallback signature."""
    info = _object(item.get("feedbackInfo"))
    rid = str(info.get("rid") or "").strip()
    if rid:
        return "rid:" + rid
    feedback_id = str(item.get("id") or "").strip()
    if feedback_id:
        return "id:" + feedback_id
    signature = "|".join(str(value or "") for value in (
        nm_id, item.get("createdDate"), item.get("valuation"),
        info.get("barcode"), info.get("userName"),
        info.get("feedbackText"), info.get("feedbackTextPros"),
        info.get("feedbackTextCons"),
    ))
    return "signature:" + hashlib.sha256(signature.encode("utf-8")).hexdigest()


def _feedbacks(payload: Any) -> tuple[list[dict[str, Any]], str]:
    if not isinstance(payload, dict):
        raise ValueError("seller_feedback_response_invalid")
    if payload.get("error") is True:
        raise ValueError("seller_feedback_response_error")
    for envelope in (payload, _object(payload.get("data")), _object(payload.get("result"))):
        entries = envelope.get("feedbacks")
        if isinstance(entries, list):
            if any(not isinstance(item, dict) for item in entries):
                raise ValueError("seller_feedback_item_invalid")
            # Rating 2.0 reads pagination independently of the feedbacks envelope.
            for location in (payload, _object(payload.get("data")), _object(payload.get("result"))):
                pages = location.get("pages")
                if pages is None or pages == {}:
                    continue
                if not isinstance(pages, dict):
                    raise ValueError("seller_feedback_pagination_invalid")
                cursor = pages.get("next")
                if cursor is None or cursor == "":
                    return entries, ""
                if type(cursor) not in (str, int) or not str(cursor).strip():
                    raise ValueError("seller_feedback_cursor_invalid")
                return entries, str(cursor or "")
            return entries, ""
    raise ValueError("seller_feedback_list_missing")


def _valuation(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or not number.is_integer():
        return None
    result = int(number)
    return result if 1 <= result <= 5 else None


def _created(value: Any) -> float:
    try:
        result = float(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    return result if math.isfinite(result) else 0


@dataclass(frozen=True)
class _Record:
    created: float
    excluded_from_rating: bool
    exclude_reason: bool
    valuation: int | None


@dataclass(frozen=True)
class FgResult:
    nm_id: str
    total_count: int
    counted_count: int
    stars: dict[int, int]
    pages: int
    fetched: int
    matched_nm_id: int
    deduped: int
    excluded_by_rating: int
    excluded_by_reason: int
    excluded_by_valuation: int
    complete: bool
    answered_pages: int
    unanswered_pages: int

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SellerFeedbackFG:
    """Accumulate pages from both Seller tabs for a single article.

    Call ``add_page`` with each successful Fetch response. It returns the
    next cursor. Call ``finish_state`` only after an empty next cursor, then
    ``result`` when both states have finished. The caller owns rate limiting.
    """

    nm_id: str
    _records: dict[str, _Record] = field(default_factory=dict)
    _pages: dict[bool, int] = field(default_factory=lambda: {False: 0, True: 0})
    _next_cursor: dict[bool, str] = field(default_factory=lambda: {False: "", True: ""})
    _finished: set[bool] = field(default_factory=set)
    _fetched: int = 0
    _matched: int = 0
    _deduped: int = 0

    def __post_init__(self) -> None:
        if not self.nm_id.isdecimal():
            raise ValueError("seller_feedback_nm_id_invalid")

    def add_page(self, payload: Any, *, answered: bool) -> str:
        if answered in self._finished:
            raise ValueError("seller_feedback_state_already_finished")
        entries, next_cursor = _feedbacks(payload)
        self._pages[answered] += 1
        self._next_cursor[answered] = next_cursor
        for item in entries:
            self._fetched += 1
            product = _object(item.get("productInfo"))
            if str(product.get("wbArticle") or "") != self.nm_id:
                continue
            self._matched += 1
            key = logical_key(item, self.nm_id)
            info = _object(item.get("feedbackInfo"))
            record = _Record(
                created=_created(item.get("createdDate")),
                excluded_from_rating=has_exclusion_value(info.get("excludedFromRating")),
                exclude_reason=has_exclusion_value(info.get("excludeFromRating")),
                valuation=_valuation(item.get("valuation")),
            )
            previous = self._records.get(key)
            if previous is not None:
                self._deduped += 1
                if record.created <= previous.created:
                    continue
            self._records[key] = record
        return next_cursor

    def finish_state(self, *, answered: bool) -> None:
        if not self._pages[answered]:
            raise ValueError("seller_feedback_state_has_no_pages")
        if self._next_cursor[answered]:
            raise ValueError("seller_feedback_state_has_next_page")
        self._finished.add(answered)

    def result(self) -> FgResult:
        stars = {score: 0 for score in range(1, 6)}
        excluded_by_rating = excluded_by_reason = excluded_by_valuation = 0
        for record in self._records.values():
            if record.excluded_from_rating:
                excluded_by_rating += 1
            elif record.exclude_reason:
                excluded_by_reason += 1
            elif record.valuation is None:
                excluded_by_valuation += 1
            else:
                stars[record.valuation] += 1
        return FgResult(
            nm_id=self.nm_id,
            total_count=len(self._records),
            counted_count=sum(stars.values()),
            stars=stars,
            pages=sum(self._pages.values()),
            fetched=self._fetched,
            matched_nm_id=self._matched,
            deduped=self._deduped,
            excluded_by_rating=excluded_by_rating,
            excluded_by_reason=excluded_by_reason,
            excluded_by_valuation=excluded_by_valuation,
            complete=self._finished == {False, True},
            answered_pages=self._pages[True],
            unanswered_pages=self._pages[False],
        )
