"""Streaming passes over a worksheet's XML inside the sandbox worker. A sheet can be far larger than what
fits in a tree in the worker's memory, so rows are handled one at a time and released.

- walk: (row number, [(column, <c> element)]) for each row in order; rows and cells without an "r"
  attribute take the next position, as the format allows. Rows or cells out of order, or outside Excel's
  grid, are damage.
- scan: the used range (cells that hold a value or a formula, not cells that are only styled), the merged
  ranges, whether the sheet has formulas and whether it is protected.
- window_rows: the cells of an area, plus the shared formula masters above it.
"""

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from ubique_hub.documents import excel_xml as xml
from ubique_hub.documents.excel_cells import RawCell, cell_flags, raw_cell
from ubique_hub.documents.excel_package import Package
from ubique_hub.documents.excel_refs import Area, check_column, check_row, parse_area, parse_cell

TAGS = ("{*}row", "{*}mergeCell", "{*}sheetProtection")
MAX_MERGES = 100_000

Cells = list[tuple[int, Any]]


@dataclass
class Facts:
    used: Area | None = None
    merged: list[Area] = field(default_factory=list)
    formulas: bool = False
    protected: bool = False


def walk(package: Package, part: str, facts: Facts | None = None) -> Iterator[tuple[int, Cells]]:
    last = 0
    for _, element in xml.stream(package.open(part), part, TAGS):
        name = xml.local(element)
        if name == "row":
            last = row_number(element, last, part)
            yield last, row_cells(element, last, part)
            xml.release(element)
        elif facts is not None:
            note(facts, name, element, part)


def note(facts: Facts, name: str, element: Any, part: str) -> None:
    if name == "sheetProtection":
        facts.protected = (element.get("sheet") or "").lower() in ("1", "true")
        return
    if len(facts.merged) >= MAX_MERGES:
        raise xml.damaged(f"{part} has more than {MAX_MERGES:,} merged ranges")
    try:
        facts.merged.append(parse_area(element.get("ref") or ""))
    except ValueError:
        raise xml.damaged(f"{part} has a merged range that is not a range") from None


def row_number(element: Any, last: int, part: str) -> int:
    text = element.get("r")
    number = last + 1 if text is None else whole(text, f"{part} has a row numbered {text!r}")
    try:
        check_row(number)
    except ValueError:
        raise xml.damaged(f"{part} has row {number}, outside the sheet") from None
    if number <= last:
        raise xml.damaged(f"{part} has rows out of order (row {number} after row {last})")
    return number


def whole(text: str, problem: str) -> int:
    if not text.strip().isdigit():
        raise xml.damaged(problem)
    return int(text)


def row_cells(element: Any, number: int, part: str) -> Cells:
    cells: Cells = []
    last = 0
    for item in element:
        if xml.local(item) == "c":
            last = cell_column(item, number, last, part)
            cells.append((last, item))
    return cells


def cell_column(item: Any, number: int, last: int, part: str) -> int:
    ref = item.get("r")
    try:
        row, col = (number, check_column(last + 1)) if ref is None else parse_cell(ref)
    except ValueError:
        raise xml.damaged(f"{part} has a cell named {ref!r} in row {number}") from None
    if row != number or col <= last:
        raise xml.damaged(f"{part} has cells out of order in row {number}")
    return col


def scan(package: Package, part: str) -> Facts:
    facts = Facts()
    for number, cells in walk(package, part, facts):
        first = last = 0
        for col, element in cells:
            value, formula = cell_flags(element)
            facts.formulas = facts.formulas or formula
            if value:
                first, last = first or col, col
        if last:
            facts.used = extend(facts.used, Area(number, first, number, last))
    return facts


def extend(used: Area | None, area: Area) -> Area:
    return area if used is None else used.union(area)


def window_rows(package: Package, part: str, area: Area) -> tuple[dict[int, list[RawCell]], dict[str, tuple[str, int, int]]]:
    """The cells inside area by row, and every shared formula master in the rows down to its bottom (a
    dependent cell inside area may belong to a master outside it)."""
    rows: dict[int, list[RawCell]] = {}
    masters: dict[str, tuple[str, int, int]] = {}
    for number, cells in walk(package, part):
        if number > area.bottom:
            break
        for col, element in cells:
            remember_master(masters, element, number, col)
            if area.contains(number, col):
                rows.setdefault(number, []).append(raw_cell(element, number, col))
    return rows, masters


def remember_master(masters: dict[str, tuple[str, int, int]], element: Any, row: int, col: int) -> None:
    formula = xml.child(element, "f")
    if formula is not None and formula.get("t") == "shared" and formula.get("ref") and formula.text:
        masters[formula.get("si") or ""] = (formula.text, row, col)
