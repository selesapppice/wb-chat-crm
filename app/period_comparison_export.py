"""Export the same filtered snapshot comparison shown in the report workspace."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException

from .analytics_calendar import MOSCOW
from .xlsx_export import Column, Sheet


_METRICS = (
    ("reports", "Отчёты", "integer"),
    ("completed", "Завершённые", "integer"),
    ("drafts", "Черновики", "integer"),
    ("operations", "Операции", "integer"),
    ("amount_kopecks", "Сумма операций, ₽", "money"),
    ("refund_amount_kopecks", "Возвраты покупателям, ₽", "money"),
    ("expense_amount_kopecks", "Расходы на решение проблем, ₽", "money"),
)
_VERSIONS = (("saved", "Сохранено"), ("current", "Сейчас"), ("delta", "Изменение"))
_BREAKDOWN = ("refund_amount_kopecks", "expense_amount_kopecks")


def _has_breakdown(saved: dict) -> bool:
    return all(saved.get(key) is not None for key in _BREAKDOWN)


def _moscow(stamp: datetime) -> str:
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(MOSCOW).strftime("%d.%m.%Y %H:%M:%S")


def comparison_sheets(comparison: dict | None, caption: str) -> list[Sheet]:
    """A missing snapshot contributes neither a zero nor a current-only value."""
    if not comparison or not comparison["days_saved"]:
        return []
    if len(comparison["days"]) > 100_000:
        raise HTTPException(413, "Слишком много дневных итогов для одного листа. Сократите период.")

    c = comparison
    coverage = (f"Сверено дней — {c['days_compared']} из {c['days_total']}. "
                f"Без итога — {c['days_total'] - c['days_saved']}. "
                f"Сравнение недоступно — {c['days_unavailable']}. С изменениями — {c['days_changed']}.")
    columns = (Column("Версия", 24),) + tuple(
        Column(label, 32 if kind == "money" else 22, kind) for _, label, kind in _METRICS
    )
    if c["days_compared"]:
        if not _has_breakdown(c["saved"]):
            coverage += " В старых итогах нет разбивки сумм. Пустые ячейки означают отсутствие данных."
        rows = tuple((label, *(c[version].get(key) for key, _, _ in _METRICS)) for version, label in _VERSIONS)
    else:
        rows = (("Нет данных для сверки", *(None for _ in _METRICS)),)
    summary = Sheet("Сверка итогов", columns, rows, coverage, caption)

    # Keep one row per day so a filtered sum never includes several versions of the same amount.
    daily_columns = (
        Column("Дата отчёта", 18, "date"), Column("Сохранено, МСК", 24), Column("Результат", 28),
    ) + tuple(Column(f"{metric} · {version}", 32 if kind == "money" else 25, kind)
              for _, metric, kind in _METRICS for _, version in _VERSIONS) + (Column("Пояснение", 70),)
    daily_rows = []
    for row in c["days"]:
        compared = row["changed"] is not None
        status = ("Есть изменения" if row["changed"] else "Совпадает") if compared else "Сверка недоступна"
        values = (row[version].get(key) if compared else None
                  for key, _, _ in _METRICS for version, _ in _VERSIONS)
        reason = row.get("reason")
        if compared and not _has_breakdown(row["saved"]):
            reason = " ".join(filter(None, (reason, "В сохранённом итоге нет разбивки возвратов и расходов.")))
        daily_rows.append((row["day"], _moscow(row["generated_at"]), status, *values, reason))
    note = ("Показаны дни с сохранённым итогом. Изменение = сейчас минус сохранённое значение. "
            "Статус и исполнитель на конец периода могут отличаться от данных на конец дня. "
            "В итог сверки входят только сопоставимые дни.")
    return [summary, Sheet("Сверка по дням", daily_columns, tuple(daily_rows), note, caption)]
