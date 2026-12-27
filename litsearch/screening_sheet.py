"""Blind screening labels for Excel. Share row validation with the CSV path."""
from __future__ import annotations

from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from .jsonio import read_bounded

_MAX_BYTES = 32 * 1024 * 1024
_TOO_LARGE = "盲评工作簿过大，请按课题抽样或改用 CSV"


class SheetTooLarge(ValueError):
    """A blind sample that must be exchanged losslessly as CSV."""


def _check_size(payload: bytes) -> None:
    if len(payload) > _MAX_BYTES:
        raise SheetTooLarge(_TOO_LARGE)
    with ZipFile(BytesIO(payload)) as files:
        if len(files.infolist()) > 256 or sum(f.file_size for f in files.infolist()) > 4 * _MAX_BYTES:
            raise SheetTooLarge(_TOO_LARGE)


def write_template(path: Path, headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> None:
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    if path.exists():
        raise FileExistsError("请使用新的标注模板文件名")
    if len(rows) >= 1_048_576 or any(
            (len(text) if text.isascii() else len(text.encode("utf-16-le")) // 2) > 32_767
            for row in rows for text in row):
        raise SheetTooLarge("数据超出 Excel 的行数或单元格长度上限，请改用 CSV")
    book = Workbook(write_only=True)
    sheet = book.create_sheet("盲评")
    sheet.freeze_panes = "B2"
    sheet.sheet_view.showGridLines = False
    last = len(rows) + 1
    sheet.auto_filter.ref = f"A1:J{last}"
    # Let Excel size wrapped data rows on opening, including multiline abstracts.
    sheet.row_dimensions[1].height = 28
    for column, width in zip("ABCDEFGHIJ", (13, 16, 22, 35, 102, 22, 32, 14, 10, 24), strict=True):
        sheet.column_dimensions[column].width = width
    choices = DataValidation(type="list", formula1='"纳入,排除,待定"', allow_blank=True,
                             showErrorMessage=True, showInputMessage=True)
    choices.promptTitle = "只填这一列"
    choices.prompt = "请展开编辑栏看完长文本，按研究问题独立判断。拿不准可选待定。只用于评测，不会批准引用。"
    choices.error = "请选择纳入、排除、待定，或留空。"
    choices.add(f"A2:A{last}")
    sheet.data_validations.append(choices)
    heading = PatternFill("solid", fgColor="134740")
    label = PatternFill("solid", fgColor="FFF0BF")
    stripe = PatternFill("solid", fgColor="EFF6F4")
    ink = Font(color="FFFFFF", bold=True)
    top = Alignment(wrap_text=True, vertical="top")
    center = Alignment(horizontal="center", vertical="center")

    def formatted_row(number, size):
        cells = []
        for index in range(size):
            cell = WriteOnlyCell(sheet)
            cell.alignment = center if number == 1 or index == 0 else top
            if number == 1:
                cell.font, cell.fill = ink, heading
            elif index == 0:
                cell.fill = label
            elif number % 2 == 0:
                cell.fill = stripe
            cells.append(cell)
        return cells

    # The write-only sheet serializes each row on append. Keep styles fixed
    # and replace every value, including blanks, before writing the next row.
    templates = {}

    def append(number, values):
        style = (number == 1, number % 2)
        cells = templates.get(style)
        if cells is None or len(cells) != len(values):
            cells = templates[style] = formatted_row(number, len(values))
        for cell, text in zip(cells, values, strict=True):
            cell.value = text
            if text is not None:
                cell.data_type = "s"
        sheet.append(cells)

    try:
        append(1, headers)
        for i, row in enumerate(rows, 2):
            append(i, (None, *row))
        templates.clear()
        buffer = BytesIO()
        book.save(buffer)
        payload = buffer.getvalue()
    finally:
        book.close()
    _check_size(payload)
    with path.open("xb") as file:
        file.write(payload)


def _rows(sheet, count: int, width: int):
    # Ignore the advertised used range. A stale dimension must not hide rows.
    sheet.reset_dimensions()
    for index, row in enumerate(sheet.iter_rows(), 1):
        if index > count + 1 or len(row) != width:
            raise ValueError(f"第 {index} 行不符合盲评模板的行列范围")
        if any(cell.data_type == "f" or (cell.value is not None and cell.data_type != "s") for cell in row):
            raise ValueError(f"第 {index} 行包含公式或非文本内容，请从原模板重新填写")
        yield tuple(cell.value or "" for cell in row)


@contextmanager
def read_labels(path: Path, count: int, width: int):
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException

    payload = read_bounded(path, _MAX_BYTES, _TOO_LARGE, limit_error=SheetTooLarge,
                           changed="盲评工作簿在读取期间大小发生变化，请重新打开")
    try:
        _check_size(payload)
        book = load_workbook(BytesIO(payload), read_only=True, data_only=False, keep_links=False)
        try:
            if len(book.sheetnames) != 1 or not book.worksheets:
                raise ValueError("请保留原始盲评工作表，不要增加工作表")
            yield _rows(book.worksheets[0], count, width)
        finally:
            book.close()
    except (BadZipFile, InvalidFileException, KeyError, TypeError, IndexError, ParseError, SyntaxError,
            RuntimeError, EOFError) as exc:
        raise ValueError("无法读取盲评工作簿，请核对 XLSX 文件") from exc
