"""Small dependency-free XLSX writer for read-only CRM exports.

Only scalar, already selected fields reach the workbook. User-provided text is
always an inline string, never an Excel formula or an XML fragment.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile


NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


@dataclass(frozen=True)
class Column:
    label: str
    width: int = 18
    kind: str = "text"  # text, date, integer, money (minor units), decimal (major units)


@dataclass(frozen=True)
class Sheet:
    name: str
    columns: tuple[Column, ...]
    rows: tuple[tuple[object, ...], ...]
    note: str
    scope: str


def _column_name(index: int) -> str:
    result = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        result = chr(65 + remainder) + result
    return result


def _xml_text(value: object) -> str:
    text = "" if value is None else str(value)
    # XML 1.0 and Excel cell text restrictions.
    text = "".join(char for char in text if ord(char) in (9, 10, 13)
                   or 32 <= ord(char) <= 0xD7FF
                   or 0xE000 <= ord(char) <= 0xFFFD
                   or 0x10000 <= ord(char) <= 0x10FFFF)
    text = text[:32767]
    if text.startswith(("=", "+", "-", "@")):
        text = "'" + text
    return escape(text, {'"': "&quot;", "'": "&apos;"})


def _text_cell(reference: str, value: object, style: int = 0) -> str:
    return f'<c r="{reference}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{_xml_text(value)}</t></is></c>'


def _data_cell(reference: str, value: object, kind: str) -> str:
    if value is None:
        return ""
    if kind == "integer" and type(value) is int:
        return f'<c r="{reference}"><v>{value}</v></c>'
    if kind == "date" and isinstance(value, date):
        serial = (value - date(1899, 12, 30)).days
        return f'<c r="{reference}" s="4"><v>{serial}</v></c>'
    if kind == "money" and isinstance(value, int) and not isinstance(value, bool):
        rubles = Decimal(value) / Decimal(100)
        return f'<c r="{reference}" s="3"><v>{rubles:.2f}</v></c>'
    if kind == "decimal" and isinstance(value, Decimal) and value.is_finite():
        return f'<c r="{reference}" s="3"><v>{value:f}</v></c>'
    return _text_cell(reference, value)


def _sheet_xml(sheet: Sheet) -> bytes:
    if not sheet.columns:
        raise ValueError("xlsx_columns_required")
    count = len(sheet.columns)
    if any(len(row) != count for row in sheet.rows):
        raise ValueError("xlsx_row_width_mismatch")
    last_column = _column_name(count)
    last_row = max(4, 4 + len(sheet.rows))
    columns = "".join(f'<col min="{idx}" max="{idx}" width="{max(8, min(70, col.width))}" customWidth="1"/>'
                      for idx, col in enumerate(sheet.columns, 1))
    title = _text_cell("A1", sheet.name, 1)
    note = _text_cell("A2", sheet.note, 5)
    scope = _text_cell("A3", sheet.scope, 5)
    header = "".join(_text_cell(f"{_column_name(idx)}4", col.label, 2)
                     for idx, col in enumerate(sheet.columns, 1))
    rows = [f'<row r="1" ht="25" customHeight="1">{title}</row>',
            f'<row r="2" ht="22" customHeight="1">{note}</row>',
            f'<row r="3" ht="22" customHeight="1">{scope}</row>',
            f'<row r="4" ht="31" customHeight="1">{header}</row>']
    for row_index, values in enumerate(sheet.rows, 5):
        cells = "".join(_data_cell(f"{_column_name(col_index)}{row_index}", value, col.kind)
                        for col_index, (col, value) in enumerate(zip(sheet.columns, values), 1))
        rows.append(f'<row r="{row_index}" ht="17" customHeight="1">{cells}</row>')
    xml = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
           f'<worksheet xmlns="{NS}"><dimension ref="A1:{last_column}{last_row}"/>'
           '<sheetViews><sheetView workbookViewId="0"><pane ySplit="4" topLeftCell="A5" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>'
           '<sheetFormatPr defaultRowHeight="17"/>'
           f'<cols>{columns}</cols><sheetData>{"".join(rows)}</sheetData>'
           f'<autoFilter ref="A4:{last_column}{last_row}"/>'
           f'<mergeCells count="3"><mergeCell ref="A1:{last_column}1"/><mergeCell ref="A2:{last_column}2"/><mergeCell ref="A3:{last_column}3"/></mergeCells>'
           '</worksheet>')
    return xml.encode("utf-8")


def _styles_xml() -> bytes:
    return (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<styleSheet xmlns="{NS}">'
            '<numFmts count="2"><numFmt numFmtId="164" formatCode="#,##0.00"/>'
            '<numFmt numFmtId="165" formatCode="dd.mm.yyyy"/></numFmts>'
            '<fonts count="3"><font><sz val="10"/><name val="Arial"/><color rgb="FF1E2430"/></font>'
            '<font><b/><sz val="10"/><name val="Arial"/><color rgb="FFFFFFFF"/></font>'
            '<font><b/><sz val="14"/><name val="Arial"/><color rgb="FF272035"/></font></fonts>'
            '<fills count="3"><fill><patternFill patternType="none"/></fill>'
            '<fill><patternFill patternType="gray125"/></fill>'
            '<fill><patternFill patternType="solid"><fgColor rgb="FF683DE0"/><bgColor indexed="64"/></patternFill></fill></fills>'
            '<borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border>'
            '<border><left/><right/><top/><bottom style="thin"><color rgb="FFD9D4E8"/></bottom><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="6">'
            '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
            '<xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"><alignment vertical="center" wrapText="1"/></xf>'
            '<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"><alignment horizontal="right"/></xf>'
            '<xf numFmtId="165" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
            '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '</cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
            '</styleSheet>').encode("utf-8")


def make_xlsx(sheets: tuple[Sheet, ...]) -> bytes:
    if not sheets or len({sheet.name for sheet in sheets}) != len(sheets):
        raise ValueError("xlsx_unique_sheets_required")
    if len(sheets) > 20:
        raise ValueError("xlsx_too_many_sheets")
    workbook_sheets = "".join(f'<sheet name="{_xml_text(sheet.name)}" sheetId="{idx}" r:id="rId{idx}"/>'
                              for idx, sheet in enumerate(sheets, 1))
    workbook = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<workbook xmlns="{NS}" xmlns:r="{REL}"><sheets>{workbook_sheets}</sheets></workbook>')
    relationship_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    worksheet_type = f"{REL}/worksheet"
    styles_type = f"{REL}/styles"
    workbook_rels = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                     f'<Relationships xmlns="{relationship_ns}">'
                     + "".join(f'<Relationship Id="rId{idx}" Type="{worksheet_type}" Target="worksheets/sheet{idx}.xml"/>'
                               for idx in range(1, len(sheets) + 1))
                     + f'<Relationship Id="rId{len(sheets)+1}" Type="{styles_type}" Target="styles.xml"/>'
                     + '</Relationships>')
    content_types = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                     '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                     '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                     '<Default Extension="xml" ContentType="application/xml"/>'
                     '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                     '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                     + "".join(f'<Override PartName="/xl/worksheets/sheet{idx}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                               for idx in range(1, len(sheets) + 1))
                     + '</Types>')
    root_rels = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                 f'<Relationships xmlns="{relationship_ns}"><Relationship Id="rId1" Type="{REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", root_rels)
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        archive.writestr("xl/styles.xml", _styles_xml())
        for idx, sheet in enumerate(sheets, 1):
            archive.writestr(f"xl/worksheets/sheet{idx}.xml", _sheet_xml(sheet))
    return output.getvalue()
