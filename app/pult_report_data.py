"""Public response fields from the analytics source; no local recalculation."""

from __future__ import annotations

import math
import re
from datetime import date, datetime, timezone

METRICS = frozenset(
    {
        "reviews",
        "additions",
        "questions",
        "answered_reviews",
        "average",
        "negative_percent",
        "submitted",
        "approved",
        "rejected",
        "pending",
        "approval_percent",
        "returns",
        "returns_resolved",
        "return_known_rub",
        *(f"star_{i}" for i in range(1, 6)),
    }
)
CURRENT = {"unanswered", "waiting_chats"}
ARTICLE_GROUPS = ("main", "fix", "unknown")
CODE = re.compile(r"[a-z0-9_]{1,40}")
COVERAGE_GROUPS = {
    "reviews",
    "questions",
    "returns",
    "orders",
    "complaints",
    "dialogs",
    "chats",
    "operators",
    "products",
    "metrics",
    "current",
    "dynamics",
    "unique_dialogs",
    "cabinets",
    *METRICS,
    *CURRENT,
}
COVERAGE_DATES = {
    "from",
    "to",
    "date_from",
    "date_to",
    "available_from",
    "available_to",
    "captured_at",
    "last_success_at",
    "last_updated_at",
    "earliest",
    "latest",
    "first_date",
    "last_date",
}
COVERAGE_COUNTS = {
    "expected",
    "covered",
    "available",
    "total",
    "count",
    "days",
    "expected_days",
    "covered_days",
    "available_days",
    "missing_days",
    "total_days",
    "missing",
    "percent",
    "expected_cabinets",
    "covered_cabinets",
    "total_cabinets",
}
COVERAGE_STATES = {
    "complete",
    "partial",
    "unknown",
    "unavailable",
    "available",
    "missing",
    "ok",
    "stale",
    "empty",
    "no_data",
    "not_collected",
}
SENSITIVE = re.compile(
    r"https?://|\b(?:password|passwd|cookie|secret|authorization|access[_ -]?token|bearer|api[_ -]?key)\b|(?:[A-Za-z]:[\\/]|/(?:home|etc|root|var|usr)/)",
    re.I,
)


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if isinstance(value, int) or math.isfinite(value) else None


def stamp(value):
    if isinstance(value, str) and len(value) <= 40:
        try:
            datetime.fromisoformat(value)
            return value
        except ValueError:
            pass
    return None


def iso_day(value):
    if isinstance(value, str) and len(value) == 10:
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    return None


def obj(value):
    return value if isinstance(value, dict) else {}


def rows(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def public_text(value, size=240):
    if not isinstance(value, str) or SENSITIVE.search(value):
        return None
    return " ".join(value.split())[:size] or None


def stats(value, keys):
    return {key: number(value[key]) for key in keys if key in obj(value)}


def cabinets(value):
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list) or not value or len(value) > 41:
        return None
    if not all(isinstance(s, str) and CODE.fullmatch(s) for s in value):
        return None
    codes = set(value)
    if "all" in codes and len(codes) != 1:
        return None
    return ",".join(sorted(codes))


def cabinet_row(row):
    code = row.get("code")
    if not isinstance(code, str) or not CODE.fullmatch(code):
        return None
    return {"code": code, "name": public_text(row.get("name")) or code}


def source_coverage(value, depth=0):
    """Only reproducible counts, dates and availability flags can cross this boundary."""
    result = {}
    for key, entry in obj(value).items():
        if key in COVERAGE_DATES:
            result[key] = stamp(entry)
        elif key in COVERAGE_COUNTS:
            result[key] = entry if isinstance(entry, bool) else number(entry)
        elif key in {"complete", "exact", "exact_for_selected", "supported"} and isinstance(entry, bool):
            result[key] = entry
        elif key == "status" and isinstance(entry, str) and entry in COVERAGE_STATES:
            result[key] = entry
        elif key in COVERAGE_GROUPS and depth < 2:
            if isinstance(entry, dict):
                result[key] = source_coverage(entry, depth + 1)
            elif isinstance(entry, bool) or entry is None:
                result[key] = entry
    return result


def cabinet_codes(catalog):
    return {
        row["id"]: label["code"]
        for row in rows(catalog)
        if type(row.get("id")) is int and (label := cabinet_row(row))
    }


def applied_filters(raw_filters, params, codes=None):
    raw = obj(raw_filters)
    expected = params.get("cabinet_ids", "all")
    actual_cabinets = cabinets(raw.get("cabinet_ids"))
    # "all" is the documented default. Specific cabinets require explicit confirmation.
    if "ids" in raw:
        ids = raw["ids"]
        codes = codes or {}
        valid = isinstance(ids, list) and bool(ids) and all(type(i) is int and i in codes for i in ids)
        # "all" means the source's CURRENT_ANALYTICS_CABINETS, not every retired catalogue entry.
        cabinet_applied = bool(
            valid and (expected == "all" or {codes[i] for i in ids} == set(expected.split(",")))
        )
    else:
        cabinet_applied = actual_cabinets == expected or ("cabinet_ids" not in raw and expected == "all")
    article_applied = raw.get("articles") == params.get("articles", "main")
    return article_applied, cabinet_applied


def metadata(data, params, source, *, cabinet_rows_match=True):
    filters = obj(data.get("filters"))
    codes = cabinet_codes(data.get("cabinet_catalog"))
    articles_ok, cabinets_ok = applied_filters(filters, params, codes)
    cabinets_ok = cabinets_ok and cabinet_rows_match
    period_ok = all(
        filters[k] == params[k]
        for k in ("group", "period", "date_from", "date_to")
        if k in params and k in filters
    )
    status = obj(data.get("status"))
    generated = stamp(data.get("generated_at"))
    captured = stamp(status.get("captured_at")) or stamp(data.get("captured_at"))
    fetched = datetime.now(timezone.utc).isoformat()
    raw_warnings = data.get("warnings")
    notes = (
        [
            public_text(n) or "Источник передал служебное предупреждение."
            for n in raw_warnings[:20]
            if isinstance(n, str) and not re.search("копилк|расходы кабинет", n, re.I)
        ]
        if isinstance(raw_warnings, list)
        else []
    )
    complete = data.get("complete") if isinstance(data.get("complete"), bool) else None
    if not articles_ok or not cabinets_ok or not period_ok:
        complete = False
        state = "unsupported"
        notes.append("Источник не подтвердил выбранные фильтры.")
    else:
        state = {True: "complete", False: "partial", None: "unknown"}[complete]
    coverage = {
        "status": state,
        "articles_applied": articles_ok,
        "cabinets_applied": cabinets_ok,
        "source": source_coverage(data.get("coverage")) if state != "unsupported" else {},
    }
    covered = []
    if state != "unsupported":
        for row in rows(data.get("coverage")):
            code = codes.get(row.get("cabinet")) if type(row.get("cabinet")) is int else None
            if not code or (
                params.get("cabinet_ids", "all") != "all" and code not in params["cabinet_ids"].split(",")
            ):
                continue
            flag = row.get("complete")
            source_tag = row.get("source")
            covered.append(
                {
                    "cabinet": code,
                    "source": source_tag
                    if isinstance(source_tag, str) and CODE.fullmatch(source_tag)
                    else None,
                    "start_at": stamp(row.get("start_at")),
                    "end_at": stamp(row.get("end_at")),
                    "complete": bool(flag) if type(flag) in (bool, int) and flag in (0, 1) else None,
                }
            )
    coverage["rows"] = covered
    return {
        "complete": complete,
        "warnings": notes,
        "coverage": coverage,
        "generated_at": generated,
        "captured_at": captured,
        "provenance": {
            "source": source,
            "generated_at": generated,
            "captured_at": captured,
            "fetched_at": fetched,
        },
    }


def trim(data, params=None, source="restricted_export"):
    params = params or {"articles": "main", "cabinet_ids": "all"}
    raw_filters = obj(data.get("filters"))
    group = raw_filters.get("group")
    period = raw_filters.get("period")
    filters = {
        "date_from": iso_day(raw_filters.get("date_from")),
        "date_to": iso_day(raw_filters.get("date_to")),
        "group": params.get("group") or (group if group in ("day", "week", "month") else None),
        "period": params.get("period")
        or (period if period in ("today", "7", "30", "3months", "all", "custom") else None),
        "articles": params.get("articles", "main"),
        "cabinet_ids": params.get("cabinet_ids", "all"),
    }
    selection = filters["cabinet_ids"]
    input_rows = rows(data.get("cabinets"))
    cabinet_rows_match = selection == "all" or all(
        row.get("code") in selection.split(",") for row in input_rows
    )
    meta = metadata(data, params, source, cabinet_rows_match=cabinet_rows_match)
    allowed = meta["coverage"]["status"] != "unsupported"
    has_data = data.get("has_data") if allowed and isinstance(data.get("has_data"), bool) else None
    has_history = allowed and has_data is not False
    unique = obj(data.get("unique_dialogs")) if allowed else {}
    output_rows = []
    for row in input_rows if allowed else []:
        label = cabinet_row(row)
        if label:
            output_rows.append(
                dict(
                    **label,
                    metrics=stats(row.get("metrics"), METRICS) if has_history else {},
                    current=stats(row.get("current"), CURRENT),
                )
            )
    return {
        **meta,
        "filters": filters,
        "has_data": has_data,
        "metrics": stats(data.get("metrics"), METRICS) if has_history else {},
        "current": stats(data.get("current"), CURRENT) if allowed else {},
        "unique_dialogs": {
            "value": number(unique.get("value")),
            "exact_for_selected": unique.get("exact_for_selected")
            if isinstance(unique.get("exact_for_selected"), bool)
            else None,
            "available_from": iso_day(unique.get("available_from")),
            "available_to": iso_day(unique.get("available_to")),
        },
        "cabinets": output_rows,
        "catalog": [label for row in rows(data.get("cabinet_catalog")) if (label := cabinet_row(row))],
        "dynamics": [
            {"date": iso_day(row.get("date")), "metrics": stats(row.get("metrics"), METRICS)}
            for row in rows(data.get("dynamics"))
            if has_history and iso_day(row.get("date"))
        ],
    }


def detail_item(row, kind, codes):
    key = row.get("key")
    identity = str(key) if type(key) is int else public_text(key, 100)
    return {
        "id": identity,
        "cabinet": codes.get(row.get("cabinet")),
        "article": identity if kind == "products" else None,
        "date": iso_day(row.get("day")) if kind == "returns" else None,
        "status": public_text(row.get("status"), 80) if kind == "returns" else None,
        "metrics": stats(row.get("metrics"), METRICS | CURRENT),
        "small_sample": row.get("small_sample") if isinstance(row.get("small_sample"), bool) else None,
    }
