"""Cell references, ranges and the JSON rows of Excel workbooks, shared by the hub side (excel.py,
excel_args.py, excel_reply.py) and the converters in the sandbox (excel_convert.py and its helpers).
Standard library only: the hub process imports it.

Rows and columns are 1-based, as in Excel: A1 is (row 1, column 1).
"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

MAX_ROWS = 1_048_576
MAX_COLS = 16_384
"""Excel's grid: rows 1 to 1,048,576, columns A to XFD."""

SHEET_KINDS = {
    "worksheet": "worksheet",
    "chartsheet": "chart sheet",
    "dialogsheet": "dialog sheet",
    "xlMacrosheet": "macro sheet",
    "xlIntlMacrosheet": "macro sheet",
}
"""Relationship types of a workbook's sheets (their last segment) and what Claude is told they are."""

_CELL = re.compile(r"\$?([A-Za-z]{1,3})\$?([0-9]{1,7})")
_COLUMN = re.compile(r"\$?([A-Za-z]{1,3})")
_ROW = re.compile(r"\$?([0-9]{1,7})")
_PLAIN_SHEET = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def column_number(letters: str) -> int:
    """A -> 1, Z -> 26, AA -> 27; ValueError outside A..XFD."""
    number = 0
    for letter in letters.upper():
        if not "A" <= letter <= "Z":
            raise ValueError(f"{letters!r} is not a column")
        number = number * 26 + ord(letter) - 64
    return check_column(number)


def column_letters(number: int) -> str:
    """1 -> A, 27 -> AA; ValueError outside the sheet."""
    check_column(number)
    letters = ""
    while number:
        number, rest = divmod(number - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def check_column(number: int) -> int:
    if not 1 <= number <= MAX_COLS:
        raise ValueError(f"column {number} is outside the sheet (A to XFD)")
    return number


def check_row(number: int) -> int:
    if not 1 <= number <= MAX_ROWS:
        raise ValueError(f"row {number} is outside the sheet (1 to {MAX_ROWS:,})")
    return number


def parse_cell(text: str) -> tuple[int, int]:
    """"B7" (or "$B$7") -> (7, 2)."""
    found = _CELL.fullmatch(text)
    if not found:
        raise ValueError(f"{text!r} is not a cell")
    return check_row(int(found[2])), column_number(found[1])


def cell_name(row: int, col: int) -> str:
    return f"{column_letters(col)}{row}"


@dataclass(frozen=True)
class Area:
    """A rectangle of cells, top-left to bottom-right inclusive."""

    top: int
    left: int
    bottom: int
    right: int

    @classmethod
    def of(cls, row1: int, col1: int, row2: int, col2: int) -> "Area":
        """The area between two corners given in any order."""
        return cls(min(row1, row2), min(col1, col2), max(row1, row2), max(col1, col2))

    @property
    def rows(self) -> int:
        return self.bottom - self.top + 1

    @property
    def cols(self) -> int:
        return self.right - self.left + 1

    @property
    def cells(self) -> int:
        return self.rows * self.cols

    @property
    def name(self) -> str:
        """ "B2:E4", or "C3" for one cell."""
        first = cell_name(self.top, self.left)
        return first if self.cells == 1 else f"{first}:{cell_name(self.bottom, self.right)}"

    def contains(self, row: int, col: int) -> bool:
        return self.top <= row <= self.bottom and self.left <= col <= self.right

    def intersects(self, other: "Area") -> bool:
        return self.intersection(other) is not None

    def intersection(self, other: "Area") -> "Area | None":
        top, left = max(self.top, other.top), max(self.left, other.left)
        bottom, right = min(self.bottom, other.bottom), min(self.right, other.right)
        return Area(top, left, bottom, right) if top <= bottom and left <= right else None

    def covers(self, other: "Area") -> bool:
        return self.intersection(other) == other

    def union(self, other: "Area") -> "Area":
        return Area(
            min(self.top, other.top), min(self.left, other.left), max(self.bottom, other.bottom), max(self.right, other.right)
        )


def parse_area(text: str) -> Area:
    """"A1:D100", "D100:A1", "C1", "C1:C1", whole columns "A:C" or whole rows "2:10"."""
    parts = text.strip().split(":")
    if len(parts) == 1:
        row, col = parse_cell(parts[0])
        return Area(row, col, row, col)
    if len(parts) != 2:
        raise ValueError(f"{text!r} is not a range")
    first, last = parts
    if _COLUMN.fullmatch(first) and _COLUMN.fullmatch(last):
        return Area.of(1, column_number(first.lstrip("$")), MAX_ROWS, column_number(last.lstrip("$")))
    if _ROW.fullmatch(first) and _ROW.fullmatch(last):
        return Area.of(check_row(int(first.lstrip("$"))), 1, check_row(int(last.lstrip("$"))), MAX_COLS)
    return Area.of(*parse_cell(first), *parse_cell(last))


def split_sheet(text: str) -> tuple[str | None, str]:
    """"Sales!A1:C3" -> ("Sales", "A1:C3"); "'It''s'!A1" -> ("It's", "A1"); "A1" -> (None, "A1")."""
    if text.startswith("'"):
        return split_quoted(text)
    if "!" not in text:
        return None, text
    name, _, rest = text.rpartition("!")
    if not name:
        raise ValueError("the sheet name before ! is empty")
    return name, rest


def split_quoted(text: str) -> tuple[str, str]:
    index = 1
    while index < len(text) - 1:
        if text[index] == "'" and text[index + 1] == "'":
            index += 2
            continue
        if text[index] == "'" and text[index + 1] == "!" and index > 1:
            return text[1:index].replace("''", "'"), text[index + 2 :]
        index += 1
    raise ValueError("a quoted sheet name must look like 'My Sheet'!A1")


def quote_sheet(name: str) -> str:
    """The sheet name as Excel writes it before "!": quoted when it is not a plain word."""
    return name if _PLAIN_SHEET.fullmatch(name) else "'" + name.replace("'", "''") + "'"


def row_json(row: Sequence[Any]) -> str:
    """One row of a read reply, compact JSON; ValueError for NaN or infinity."""
    return json.dumps(list(row), ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def row_size(row: Sequence[Any]) -> int:
    return len(row_json(row))


def rows_json(rows: Sequence[Sequence[Any]]) -> str:
    """The 2D array of a read reply: valid JSON with one row per line."""
    if not rows:
        return "[]"
    return "[\n" + ",\n".join(row_json(row) for row in rows) + "\n]"


ROWS_JSON_OVERHEAD = len("[\n\n]")
"""Characters rows_json adds besides the rows and the ",\n" between them."""
