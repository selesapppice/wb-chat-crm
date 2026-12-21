"""Verify that saved vs current figures survive XLSX serialization as numbers."""

from datetime import date, datetime, timezone
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from app.period_comparison_export import comparison_sheets
from app.xlsx_export import NS, make_xlsx


def _figures(reports, completed, drafts, operations, amount, refund=None, expense=None):
    return dict(reports=reports, completed=completed, drafts=drafts,
                operations=operations, amount_kopecks=amount,
                refund_amount_kopecks=refund, expense_amount_kopecks=expense)


def _day(n, saved=None, current=None, delta=None, changed=None, reason=None):
    return dict(day=date(2026, 12, n), generated_at=datetime(2026, 12, n, 22, 5, 4, tzinfo=timezone.utc),
                scheduled_for=datetime(2026, 12, n, 15, tzinfo=timezone.utc), timezone_name="UTC",
                saved=saved, current=current, delta=delta, changed=changed, reason=reason)


def _cells(archive, index):
    root = ET.fromstring(archive.read(f"xl/worksheets/sheet{index}.xml"))
    assert not root.findall(f".//{{{NS}}}f")
    return {node.get("r"): ("".join(node.itertext()), node.get("s"))
            for node in root.findall(f".//{{{NS}}}c")}


def test_partial_comparison_uses_only_comparable_days_and_numeric_signed_amounts():
    saved = _figures(2, 1, 1, 2, 12550, 10025, 2525)
    current = _figures(2, 2, 0, 1, 10000, 10000, 0)
    delta = _figures(0, 1, -1, -1, -2550, -25, -2525)
    empty = _figures(0, 0, 0, 0, 0, 0, 0)
    blocked = _day(4, current=_figures(5, 2, 3, 8, 987654), reason="Кабинет не входил в итог")
    comparison = dict(days_total=7, days_saved=3, days_compared=2, days_changed=1, days_unavailable=1,
                      saved=saved, current=current, delta=delta,
                      days=[_day(1, saved, current, delta, True), _day(3, empty, empty, empty, False), blocked])
    caption = "01.12.2026 — 07.12.2026 · ИП Проверка · Артикул 123"
    sheets = comparison_sheets(comparison, caption)
    assert [s.name for s in sheets] == ["Сверка итогов", "Сверка по дням"]
    with ZipFile(BytesIO(make_xlsx(tuple(sheets)))) as archive:
        totals = _cells(archive, 1)
        daily = _cells(archive, 2)
    assert "2 из 7" in totals["A2"][0] and "Без итога — 4" in totals["A2"][0]
    assert totals["A3"][0] == daily["A3"][0] == caption
    assert [totals[f"F{n}"] for n in (5, 6, 7)] == [("125.50", "3"), ("100.00", "3"), ("-25.50", "3")]
    assert totals["G4"][0] == "Возвраты покупателям, ₽"
    assert totals["H4"][0] == "Расходы на решение проблем, ₽"
    assert [totals[f"G{n}"] for n in (5, 6, 7)] == [("100.25", "3"), ("100.00", "3"), ("-0.25", "3")]
    assert [totals[f"H{n}"] for n in (5, 6, 7)] == [("25.25", "3"), ("0.00", "3"), ("-25.25", "3")]
    assert totals["D7"] == ("-1", None)
    assert daily["A5"] == (str((date(2026, 12, 1) - date(1899, 12, 30)).days), "4")
    assert daily["B5"][0] == "02.12.2026 01:05:04"
    assert daily["C5"][0] == "Есть изменения"
    assert [daily[f"{col}5"] for col in "PQR"] == [totals[f"F{n}"] for n in (5, 6, 7)]
    assert [daily[f"{col}5"] for col in "STU"] == [totals[f"G{n}"] for n in (5, 6, 7)]
    assert [daily[f"{col}5"] for col in "VWX"] == [totals[f"H{n}"] for n in (5, 6, 7)]
    assert daily["C6"][0] == "Совпадает" and daily["R6"] == ("0.00", "3")
    assert daily["C7"][0] == "Сверка недоступна" and daily["Y7"][0] == blocked["reason"]
    assert not any(f"{col}7" in daily for col in "DEFGHIJKLMNOPQRSTUVWX")


def test_legacy_split_cells_remain_blank_while_current_and_total_amounts_are_numeric():
    saved = _figures(1, 1, 0, 1, 6000)
    current = _figures(1, 1, 0, 1, 6000, 0, 6000)
    delta = _figures(0, 0, 0, 0, 0)
    comparison = dict(days_total=1, days_saved=1, days_compared=1, days_changed=0, days_unavailable=0,
                      saved=saved, current=current, delta=delta, days=[_day(1, saved, current, delta, False)])
    with ZipFile(BytesIO(make_xlsx(tuple(comparison_sheets(comparison, "День"))))) as archive:
        totals = _cells(archive, 1)
        daily = _cells(archive, 2)
    assert "нет разбивки" in totals["A2"][0] and "нет разбивки" in daily["Y5"][0]
    assert totals["F7"] == daily["R5"] == ("0.00", "3")
    assert totals["G6"] == daily["T5"] == ("0.00", "3")
    assert totals["H6"] == daily["W5"] == ("60.00", "3")
    assert not {"G5", "H5", "G7", "H7"}.intersection(totals)
    assert not {"S5", "U5", "V5", "X5"}.intersection(daily)


def test_no_saved_days_and_no_comparable_days_have_distinct_exports():
    assert comparison_sheets(None, "") == []
    assert comparison_sheets({"days_saved": 0}, "") == []
    comparison = dict(days_total=1, days_saved=1, days_compared=0, days_changed=0, days_unavailable=1,
                      saved=None, current=None, delta=None, days=[_day(1, reason="=untrusted")])
    with ZipFile(BytesIO(make_xlsx(tuple(comparison_sheets(comparison, "День"))))) as archive:
        totals = _cells(archive, 1)
        daily = _cells(archive, 2)
    assert totals["A5"][0] == "Нет данных для сверки" and "F5" not in totals
    assert daily["Y5"][0] == "'=untrusted" and "R5" not in daily
