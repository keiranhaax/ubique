"""Cell values inside the sandbox worker: the shared strings, the number formats that make a number a date
or a time, and the value read_file shows for a cell.

What a cell shows:

- a formula cell: its cached value (the result Excel saved), or "=" and the formula when the file holds no
  cached value or when read_file's options ask for formulas; a shared formula's text is rebuilt for each
  cell of the group;
- text: as it is, with an apostrophe in front when writing it back would otherwise give another type
  (excel_typing.quote); rich text runs joined, phonetic guides left out;
- numbers: JSON numbers (whole numbers without ".0"); true and false; errors as their text ("#DIV/0!");
- a number with a date or time format: ISO 8601 text, "2024-03-15" (no time of day),
  "2024-03-15T14:30:00", "14:30:00" (a time format and less than a day) or "36:00:00" (a duration format).
"""

import datetime
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from openpyxl.formula.tokenizer import TokenizerError
from openpyxl.formula.translate import Translator, TranslatorError
from openpyxl.styles.numbers import BUILTIN_FORMATS, is_date_format, is_datetime, is_timedelta_format
from openpyxl.utils.datetime import CALENDAR_MAC_1904, CALENDAR_WINDOWS_1900, from_excel

from ubique_hub.documents import excel_xml as xml
from ubique_hub.documents.excel_package import Package
from ubique_hub.documents.excel_refs import cell_name
from ubique_hub.documents.excel_typing import quote

_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
WHOLE_LIMIT = 1e15
"""Whole numbers below this are shown without ".0"."""


@dataclass(frozen=True)
class RawCell:
    """One <c> element, as read from the sheet."""

    row: int
    col: int
    type: str
    style: int
    value: str | None
    inline: str | None
    formula: str | None
    shared: str | None
    """The group id (si) of a shared formula, master or dependent."""


@dataclass
class Book:
    """What display needs to know about the workbook."""

    kinds: tuple[str | None, ...] = ()
    epoch: datetime.datetime = CALENDAR_WINDOWS_1900
    strings: dict[int, str] = field(default_factory=dict)
    shared: dict[str, tuple[str, int, int]] = field(default_factory=dict)
    """si -> (master formula, its row, its column)."""

    def kind(self, style: int) -> str | None:
        return self.kinds[style] if 0 <= style < len(self.kinds) else None


def raw_cell(element: Any, row: int, col: int) -> RawCell:
    formula, value, inline = xml.child(element, "f"), xml.child(element, "v"), xml.child(element, "is")
    shared = formula.get("si") if formula is not None and formula.get("t") == "shared" else None
    return RawCell(
        row,
        col,
        element.get("t") or "n",
        style_index(element.get("s")),
        value.text if value is not None else None,
        si_text(inline) if inline is not None else None,
        formula.text if formula is not None and formula.text else None,
        shared,
    )


def cell_flags(element: Any) -> tuple[bool, bool]:
    """(holds a value, holds a formula) for a <c> element; a styled empty cell holds neither."""
    value = formula = False
    for item in element:
        name = xml.local(item)
        formula = formula or name == "f"
        value = value or name in ("f", "is") or (name == "v" and bool(item.text))
    return value, formula


def style_index(text: str | None) -> int:
    return int(text) if text and text.isdigit() else 0


def si_text(element: Any) -> str:
    """The text of a shared string or inline string: plain, or rich text runs joined (no phonetic runs)."""
    parts = []
    for item in element:
        name = xml.local(item)
        if name == "t":
            parts.append(item.text or "")
        elif name == "r":
            run = xml.child(item, "t")
            parts.append(run.text or "" if run is not None else "")
    return "".join(parts)


# --- styles ------------------------------------------------------------------------------------------


def format_kind(code: str | None) -> str | None:
    """"date", "datetime", "time", "duration" or None for a number format code."""
    if not code:
        return None
    if is_timedelta_format(code):
        return "duration"
    return is_datetime(code) if is_date_format(code) else None


def style_kinds(root: Any) -> tuple[str | None, ...]:
    """The date kind of each cell format (cellXfs) in a styles part."""
    custom = {number_id(item): item.get("formatCode") for item in xml.children(xml.child(root, "numFmts"), "numFmt")}
    formats = xml.children(xml.child(root, "cellXfs"), "xf")
    return tuple(format_kind(custom.get(number_id(xf)) or BUILTIN_FORMATS.get(number_id(xf))) for xf in formats)


def number_id(element: Any) -> int:
    text = element.get("numFmtId") or ""
    return int(text) if text.isdigit() else 0


def load_kinds(package: Package) -> tuple[str | None, ...]:
    rel = package.rel(package.workbook, "styles")
    return style_kinds(package.tree(rel.target)) if rel and package.has(rel.target) else ()


def epoch(package: Package) -> datetime.datetime:
    return CALENDAR_MAC_1904 if package.date1904 else CALENDAR_WINDOWS_1900


# --- shared strings ------------------------------------------------------------------------------------


def load_strings(package: Package, wanted: set[int]) -> dict[int, str]:
    """The shared strings with the indexes in wanted, read in one pass that stops after the last one."""
    if not wanted:
        return {}
    rel = package.rel(package.workbook, "sharedStrings")
    if rel is None or not package.has(rel.target):
        raise xml.damaged("its cells refer to shared strings, but it has none")
    found: dict[int, str] = {}
    last = max(wanted)
    for index, (_, item) in enumerate(xml.stream(package.open(rel.target), rel.target, ("{*}si",))):
        if index in wanted:
            found[index] = si_text(item)
        xml.release(item)
        if index >= last:
            break
    missing = wanted - found.keys()
    if missing:
        raise xml.damaged(f"a cell refers to shared string {min(missing)}, which does not exist")
    return found


def string_indexes(cells: Iterable[RawCell]) -> set[int]:
    indexes = set()
    for cell in cells:
        if cell.type == "s" and cell.value is not None:
            indexes.add(string_index(cell))
    return indexes


def string_index(cell: RawCell) -> int:
    text = (cell.value or "").strip()
    if not text.isdigit():
        raise xml.damaged(f"cell {cell_name(cell.row, cell.col)} refers to a shared string by {cell.value!r}")
    return int(text)


# --- what a cell shows --------------------------------------------------------------------------------


def display(cell: RawCell, book: Book, formulas: bool) -> Any:
    formula = formula_text(cell, book)
    if formula is not None and (formulas or (cell.value is None and cell.type != "inlineStr")):
        return "=" + formula
    return cached(cell, book)


def formula_text(cell: RawCell, book: Book) -> str | None:
    if cell.formula is not None or cell.shared is None or cell.shared not in book.shared:
        return cell.formula
    master, row, col = book.shared[cell.shared]
    return translate(master, (row, col), (cell.row, cell.col))


def translate(formula: str, origin: tuple[int, int], target: tuple[int, int]) -> str | None:
    """A shared formula as it reads in another cell of its group (references moved), or None."""
    try:
        moved = Translator("=" + formula, origin=cell_name(*origin)).translate_formula(cell_name(*target))
    except (TranslatorError, TokenizerError, ValueError):
        return None
    return moved[1:]


def cached(cell: RawCell, book: Book) -> Any:
    if cell.type == "inlineStr":
        return quote(cell.inline or "")
    if cell.value is None:
        return None
    return CACHED.get(cell.type, numeric)(cell, book)


def shared_text(cell: RawCell, book: Book) -> Any:
    return quote(book.strings[string_index(cell)])


def numeric(cell: RawCell, book: Book) -> Any:
    value = number(cell.value or "")
    if isinstance(value, str):
        return quote(value)
    kind = book.kind(cell.style)
    return date_text(value, kind, book.epoch) if kind else value


CACHED = {
    "s": shared_text,
    "str": lambda cell, book: quote(cell.value or ""),
    "b": lambda cell, book: (cell.value or "").strip().lower() in ("1", "true"),
    "e": lambda cell, book: cell.value,
    "d": lambda cell, book: cell.value,
}


def number(text: str) -> int | float | str:
    """A cell's number: an int when it is whole, a float, or the raw text when it is not a number."""
    if not _NUMBER.fullmatch(text.strip()):
        return text
    value = float(text)
    return int(value) if value.is_integer() and abs(value) < WHOLE_LIMIT else value


def date_text(value: int | float, kind: str, start: datetime.datetime) -> Any:
    """A date-formatted number as ISO 8601 text (the number itself when it is no valid date)."""
    if value < 0:
        return value
    if kind == "duration":
        return duration_text(value)
    try:
        moment = from_excel(value, start)
    except (OverflowError, ValueError):
        return value
    if isinstance(moment, datetime.time):
        return moment.isoformat()
    return moment.date().isoformat() if moment.time() == datetime.time(0) else moment.isoformat()


def duration_text(value: float) -> str:
    """Days as hours:minutes:seconds, hours not capped at 24 ("36:00:00")."""
    seconds, micro = divmod(round(value * 86_400_000_000), 1_000_000)
    hours, rest = divmod(seconds, 3600)
    text = f"{hours}:{rest // 60:02d}:{rest % 60:02d}"
    return text + (f".{micro:06d}".rstrip("0") if micro else "")
