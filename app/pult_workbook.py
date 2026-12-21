"""Rebuild the four-sheet source workbook from allowed analytics cells only.

The owner's workbook includes company-wide billing, costs and internal stock data
even for a single selected cabinet. None of its package parts are forwarded.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from .pult_report_data import METRICS, applied_filters, iso_day, public_text, stamp
from .xlsx_export import Column, Sheet, make_xlsx

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
MAX_XML_BYTES = 24_000_000
DETAIL_COLUMNS = {"Без ответа сейчас", "Чаты ждут сейчас", "Дата снимка"}
METRIC_LABEL = {
    "reviews": "Отзывы",
    "additions": "Дополнения отзывов",
    "questions": "Вопросы",
    "answered_reviews": "Ответы на отзывы",
    "average": "Средняя оценка",
    "negative_percent": "Доля негатива, %",
    "submitted": "Жалобы",
    "approved": "Одобрено",
    "rejected": "Отклонено",
    "pending": "На рассмотрении",
    "approval_percent": "Одобрено, %",
    "returns": "Заявки на возврат",
    "returns_resolved": "Решённые возвраты",
    "return_known_rub": "Сумма по известным ценам, ₽",
    **{f"star_{i}": f"Оценка {i} ★" for i in range(1, 6)},
}


def _xml(book, name):
    info = book.getinfo(name)
    if info.file_size > MAX_XML_BYTES:
        raise ValueError("sheet size")
    raw = book.read(info)
    if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
        raise ValueError("unsupported xml")
    return ET.fromstring(raw)


def _paths(book):
    names = _xml(book, "xl/workbook.xml").find(NS + "sheets")
    rels = {r.get("Id"): r for r in _xml(book, "xl/_rels/workbook.xml.rels")}
    result = {}
    for entry in names if names is not None else ():
        rel = rels[entry.attrib[REL + "id"]]
        target = rel.attrib["Target"].removeprefix("/xl/")
        if rel.get("TargetMode") or not re.fullmatch(r"worksheets/sheet[0-9]+\.xml", target):
            raise ValueError("unexpected sheet")
        result[entry.attrib["name"]] = "xl/" + target
    return result


def _cells(book, path):
    sheet = _xml(book, path)
    for row in sheet.iterfind(f"{NS}sheetData/{NS}row"):
        cells = {}
        for cell in row.iterfind(NS + "c"):
            col = re.fullmatch(r"([A-Z]{1,3})[0-9]+", cell.attrib["r"])
            if not col:
                raise ValueError("cell coordinate")
            value = None
            if cell.find(NS + "f") is None:
                if cell.get("t") == "inlineStr":
                    value = "".join(t.text or "" for t in cell.iter(NS + "t"))
                elif cell.get("t", "n") in {"n", "b"}:
                    text = cell.findtext(NS + "v")
                    if text and len(text) <= 64:
                        dec = Decimal(text)
                        value = dec if dec.is_finite() and (not dec or -32 <= dec.adjusted() <= 32) else None
            cells[col[1]] = value
        yield cells


def _number(value):
    return value if isinstance(value, Decimal) else None


def public_workbook(blob, params, codes, cabinet_names, has_history):
    if not isinstance(blob, bytes) or len(blob) > 16_000_000:
        raise ValueError("invalid workbook")
    try:
        with ZipFile(BytesIO(blob)) as book:
            paths = _paths(book)
            raw_filters = next(
                json.loads(r["B"])
                for r in _cells(book, paths["Правила и ограничения"])
                if r.get("A") == "Фильтры"
            )
            if not isinstance(raw_filters, dict) or not all(applied_filters(raw_filters, params, codes)):
                raise ValueError("filter mismatch")
            for key in ("group", "period", "date_from", "date_to"):
                if key in params and raw_filters.get(key) != params[key]:
                    raise ValueError("filter mismatch")
            scope = " · ".join(
                (
                    params["cabinet_ids"],
                    params["articles"],
                    iso_day(raw_filters.get("date_from")) or "",
                    iso_day(raw_filters.get("date_to")) or "",
                    params["group"],
                )
            )
            figures = []
            for row in _cells(book, paths["Обзор"]):
                key = row.get("A")
                if key in METRICS:
                    figures.append((METRIC_LABEL[key], _number(row.get("B")) if has_history else None))
            if not figures:
                raise ValueError("missing metrics")
            sheets = [
                Sheet(
                    "Обзор",
                    (Column("Показатель", 35), Column("Значение", 22, "decimal")),
                    tuple(figures),
                    "Показатели источника. Суммы возвратов включают только известные цены.",
                    scope,
                )
            ]
            for name, first in (("Кабинеты", "Кабинет"), ("Динамика", "Период")):
                all_rows = iter(_cells(book, paths[name]))
                headers = next(all_rows)
                if headers.get("A") != first:
                    raise ValueError("missing heading")
                allowed = [
                    (col, label)
                    for col, label in headers.items()
                    if col == "A" or label in METRICS or (name == "Кабинеты" and label in DETAIL_COLUMNS)
                ]
                columns = tuple(
                    Column(
                        METRIC_LABEL.get(label, label),
                        22,
                        "text" if col == "A" or label == "Дата снимка" else "decimal",
                    )
                    for col, label in allowed
                )
                values = []
                for row in all_rows:
                    identity = public_text(row.get("A")) if name == "Кабинеты" else iso_day(row.get("A"))
                    if identity:
                        if name == "Кабинеты" and identity not in cabinet_names:
                            raise ValueError("cabinet mismatch")
                        values.append(
                            tuple(
                                identity
                                if col == "A"
                                else stamp(row.get(col))
                                if label == "Дата снимка"
                                else _number(row.get(col))
                                if has_history or label in DETAIL_COLUMNS
                                else None
                                for col, label in allowed
                            )
                        )
                sheets.append(Sheet(name, columns, tuple(values), "", scope))
    except (
        BadZipFile,
        KeyError,
        TypeError,
        ArithmeticError,
        ET.ParseError,
        StopIteration,
        RuntimeError,
    ) as error:
        raise ValueError("invalid workbook") from error
    return make_xlsx(tuple(sheets))
