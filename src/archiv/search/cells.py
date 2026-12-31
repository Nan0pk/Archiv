"""Where a spreadsheet cell or a PDF table cell sits."""

from __future__ import annotations

import re
from typing import Final, NamedTuple

SPREADSHEET_KINDS: Final[frozenset[str]] = frozenset({"xlsx", "xls", "ods", "ots", "fods"})
_A1_CELL_RE: Final[re.Pattern[str]] = re.compile(r"^([A-Za-z]+)(\d+)$")


class CellPosition(NamedTuple):
    table: str
    """The sheet's name, or which table of which page for a PDF."""
    row: int
    column: int


def _column_index_from_letters(letters: str) -> int:
    index = 0
    for char in letters.upper():
        index = index * 26 + (ord(char) - ord("A") + 1)
    return index


def column_letters(column: int) -> str:
    """The spreadsheet name of a column counted from 1: A, B, ... Z, AA."""

    letters = ""
    while column > 0:
        column, remainder = divmod(column - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters


def cell_position(locator: dict[str, object], kind: str) -> CellPosition | None:
    """Which table, row and column a cited cell is in, or None if it is not a cell.

    Handles both locator shapes this project's spreadsheet normalizers emit:
    xlsx/xls use A1 notation (``{"sheet", "cell"}``); ods/ots/fods use numeric
    coordinates (``{"sheet", "row", "column"}``, sometimes plus ``"formula"``).
    """

    if kind == "pdf":
        page, table = locator.get("page"), locator.get("table_index")
        if not isinstance(page, int) or not isinstance(table, int):
            return None
        name = f"page_{page}_table_{table}"
    elif kind in SPREADSHEET_KINDS:
        sheet = locator.get("sheet")
        if not isinstance(sheet, str):
            return None
        name = sheet
        cell = locator.get("cell")
        if isinstance(cell, str):
            match = _A1_CELL_RE.match(cell)
            if match is None:
                return None
            column = _column_index_from_letters(match.group(1))
            return CellPosition(name, int(match.group(2)), column)
    else:
        return None
    row, column = locator.get("row"), locator.get("column")
    if isinstance(row, int) and isinstance(column, int):
        return CellPosition(name, row, column)
    return None
