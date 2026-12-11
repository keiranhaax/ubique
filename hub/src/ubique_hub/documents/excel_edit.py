"""Changing cells inside a worksheet's XML, in the sandbox worker, one row at a time: the sheet is streamed,
each row is changed if it must be and serialised, and the rows are put back into the sheet's own skeleton
(everything outside sheetData, kept as a tree). Memory stays near one row however large the sheet is, and
everything the edit does not touch keeps its XML: other cells, their styles, row heights, merged ranges,
conditional formats, data validation, hyperlinks, drawings and extensions.

What a write does to a cell: its value children (f, v, is) and its type attributes (t, cm, vm) are
replaced; its style (s) stays. A new cell takes the row's style, else its column's. A date or time gets a
date format when the cell's format shows none (excel_book.StyleBook). Text goes in as an inline string,
a formula without a cached value (the workbook is set to recalculate on open).

Before a row changes, shared formulas whose group overlaps the change are written out cell by cell (each
cell gets its own formula text), so no cell depends on a master that is overwritten. An array formula
must be replaced whole, and a merged range takes a value only in its top-left cell; anything else is
refused before the package is written.
"""

import bisect
import datetime
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import IO, Any

from lxml import etree
from openpyxl.utils.datetime import to_excel

from ubique_hub.documents import excel_xml as xml
from ubique_hub.documents.excel_book import StyleBook
from ubique_hub.documents.excel_cells import translate
from ubique_hub.documents.excel_refs import MAX_ROWS, Area, cell_name, parse_area
from ubique_hub.documents.excel_scan import row_cells, row_number
from ubique_hub.documents.types import ConversionError

TAGS = ("{*}worksheet", "{*}sheetData", "{*}row", "{*}dimension", "{*}cols", "{*}mergeCell", "{*}sheetProtection")
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_DECLARATION = re.compile(rb'\sxmlns(?::([A-Za-z_][\w.-]*))?="([^"]*)"')
VALUE_CHILDREN = ("f", "v", "is")
TYPE_ATTRIBUTES = ("t", "cm", "vm")


@dataclass(frozen=True)
class Changes:
    """The cells to write: row -> column -> typed cell (None clears it)."""

    cells: dict[int, dict[int, Any]]
    area: Area | None
    """Their bounding area; None when there is nothing to write."""
    whole: bool
    """Every cell of area is in cells (a range edit), so an array formula inside it is replaced whole."""

    @classmethod
    def block(cls, top: int, left: int, rows: Sequence[Sequence[Any]], whole: bool) -> "Changes":
        cells = {top + r: {left + c: value for c, value in enumerate(row)} for r, row in enumerate(rows) if row}
        if not cells:
            return cls({}, None, whole)
        right = max(max(columns) for columns in cells.values())
        return cls(cells, Area(min(cells), left, max(cells), right), whole)

    def filled(self) -> Area | None:
        """The bounding area of the cells that get a value (not cleared)."""
        spots = [(row, col) for row, columns in self.cells.items() for col, value in columns.items() if value is not None]
        if not spots:
            return None
        rows, cols = [row for row, _ in spots], [col for _, col in spots]
        return Area(min(rows), min(cols), max(rows), max(cols))


@dataclass
class Report:
    formulas: bool = False
    """The sheet held a formula, or one was written."""
    protected: bool = False


class CellWriter:
    """Writes typed cells (excel_typing.classify) into <c> elements."""

    def __init__(self, styles: StyleBook, start: datetime.datetime):
        self.styles = styles
        self.start = start

    def write(self, cell: Any, value: Any) -> bool:
        """Replace cell's value with value; True when it is a formula."""
        for item in list(cell):
            if xml.local(item) in VALUE_CHILDREN:
                cell.remove(item)
        for name in TYPE_ATTRIBUTES:
            cell.attrib.pop(name, None)
        if value is None:
            return False
        if isinstance(value, dict):
            return self.write_special(cell, value)
        self.write_plain(cell, value)
        return False

    def write_plain(self, cell: Any, value: Any) -> None:
        if isinstance(value, bool):
            cell.set("t", "b")
            add(cell, "v").text = "1" if value else "0"
        elif isinstance(value, (int, float)):
            add(cell, "v").text = number_text(value)
        else:
            cell.set("t", "inlineStr")
            text = add(add(cell, "is"), "t")
            text.text = value
            if value != value.strip():
                text.set(XML_SPACE, "preserve")

    def write_special(self, cell: Any, value: Mapping[str, Any]) -> bool:
        if "formula" in value:
            add(cell, "f").text = value["formula"]
            return True
        if "error" in value:
            cell.set("t", "e")
            add(cell, "v").text = value["error"]
            return False
        cell.set("s", self.styles.date_style(cell.get("s"), value["kind"]))
        add(cell, "v").text = number_text(self.serial(value))
        return False

    def serial(self, value: Mapping[str, Any]) -> float:
        if "time" in value:
            return value["time"] / 86_400
        serial = to_excel(datetime.datetime.fromisoformat(value["date"]), self.start)
        if serial < 0:
            raise ConversionError(f"{value['date'][:10]} is before {self.start.year + 1}, where this workbook's dates start")
        return serial


def add(parent: Any, name: str) -> Any:
    """A new child of a cell or inline string, before an extLst if there is one."""
    item = parent.makeelement(f"{{{xml.namespace(parent)}}}{name}" if xml.namespace(parent) else name, {})
    extension = xml.child(parent, "extLst")
    if extension is not None:
        extension.addprevious(item)
    else:
        parent.append(item)
    return item


def number_text(value: int | float) -> str:
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    return repr(value)


@dataclass
class Group:
    formula: str
    row: int
    col: int
    expand: bool


@dataclass
class Rewrite:
    """The state of one pass over a sheet (see rewrite_sheet)."""

    part: str
    changes: Changes
    writer: CellWriter
    root: Any = None
    sheet_data: Any = None
    dimension: Any = None
    columns: list[tuple[int, int, str]] = field(default_factory=list)
    merges: list[Area] = field(default_factory=list)
    groups: dict[str, Group] = field(default_factory=dict)
    orphans: set[str] = field(default_factory=set)
    out: list[bytes] = field(default_factory=list)
    pending: list[int] = field(default_factory=list)
    last: int = 0
    report: Report = field(default_factory=Report)

    def __post_init__(self) -> None:
        self.pending = sorted(self.changes.cells, reverse=True)

    def handle(self, event: str, element: Any) -> None:
        name = xml.local(element)
        if event == "start":
            self.start(name, element)
        elif name == "row" and element.getparent() is self.sheet_data:
            self.row(element)
        else:
            self.end(name, element)

    def start(self, name: str, element: Any) -> None:
        if name == "worksheet" and self.root is None:
            self.root = element
        elif name == "sheetData" and self.sheet_data is None:
            self.sheet_data = element

    def end(self, name: str, element: Any) -> None:
        if name == "dimension":
            self.dimension = element
        elif name == "cols":
            self.columns = column_styles(element)
        elif name == "mergeCell":
            self.merges.append(area_or_damage(element.get("ref"), self.part, "a merged range"))
        elif name == "sheetProtection":
            self.report.protected = (element.get("sheet") or "").lower() in ("1", "true")

    def row(self, element: Any) -> None:
        number = row_number(element, self.last, self.part)
        self.last = number
        self.new_rows_before(number)
        element.set("r", str(number))
        cells = row_cells(element, number, self.part)
        for col, cell in cells:
            self.formula(cell, number, col)
        if self.pending and self.pending[-1] == number:
            self.pending.pop()
            self.apply(element, number, dict(cells))
        self.out.append(self.serialize(element))
        xml.release(element)

    def new_rows_before(self, number: int) -> None:
        while self.pending and self.pending[-1] < number:
            row = self.pending.pop()
            element = etree.Element(f"{{{xml.namespace(self.sheet_data)}}}row", {"r": str(row)}, nsmap=self.sheet_data.nsmap)
            self.apply(element, row, {})
            self.out.append(self.serialize(element))

    def apply(self, element: Any, number: int, cells: dict[int, Any]) -> None:
        for col, cell in cells.items():
            cell.set("r", cell_name(number, col))
        columns, end = sorted(cells), xml.child(element, "extLst")
        for col, value in sorted(self.changes.cells[number].items()):
            cell = cells.get(col)
            if cell is None and value is None:
                continue
            if cell is None:
                before = anchor(columns, cells, col, end)
                cell = cells[col] = new_cell(element, number, col, before, self.default_style(element, col))
            self.report.formulas = self.writer.write(cell, value) or self.report.formulas
        element.attrib.pop("spans", None)

    def default_style(self, element: Any, col: int) -> str | None:
        if (element.get("customFormat") or "").lower() in ("1", "true") and element.get("s"):
            return element.get("s")
        return next((style for first, last, style in self.columns if first <= col <= last), None)

    def formula(self, cell: Any, number: int, col: int) -> None:
        formula = xml.child(cell, "f")
        if formula is None:
            return
        self.report.formulas = True
        kind = formula.get("t")
        if kind == "shared":
            self.shared(formula, number, col)
        elif kind in ("array", "dataTable") and formula.get("ref"):
            self.array(formula)

    def shared(self, formula: Any, number: int, col: int) -> None:
        group_id = formula.get("si") or ""
        if formula.get("ref") is not None and formula.text:
            self.master(formula, group_id, number, col)
        else:
            self.dependent(formula, group_id, number, col)

    def master(self, formula: Any, group_id: str, number: int, col: int) -> None:
        """The first cell of a shared formula group: the group is written out cell by cell when the change
        overlaps it."""
        area = area_or_damage(formula.get("ref"), self.part, "a shared formula range")
        expand = self.changes.area is not None and area.intersects(self.changes.area)
        if expand and group_id in self.orphans:
            raise xml.damaged(f"{self.part} has cells of a shared formula before its first cell")
        self.groups[group_id] = Group(formula.text, number, col, expand)
        if expand:
            unshare(formula)

    def dependent(self, formula: Any, group_id: str, number: int, col: int) -> None:
        group = self.groups.get(group_id)
        if group is None:
            self.orphans.add(group_id)
            return
        if not group.expand:
            return
        moved = translate(group.formula, (group.row, group.col), (number, col))
        if moved is None:
            raise ConversionError(
                f"the shared formula at {cell_name(group.row, group.col)} cannot be copied to {cell_name(number, col)}, "
                "so its cells cannot be changed one by one"
            )
        formula.text = moved
        unshare(formula)

    def array(self, formula: Any) -> None:
        area = area_or_damage(formula.get("ref"), self.part, "an array formula range")
        if self.changes.area is None or not area.intersects(self.changes.area):
            return
        if not (self.changes.whole and self.changes.area.covers(area)):
            raise ConversionError(
                f"{area.name} holds an array formula, and its cells can only be replaced all at once: write all of "
                f"{area.name} in one edit, or leave it out"
            )

    def serialize(self, element: Any) -> bytes:
        data = etree.tostring(element, encoding="UTF-8", xml_declaration=False, with_tail=False)
        return strip_declarations(data, self.sheet_data.nsmap)

    def finish(self) -> tuple[bytes, Report]:
        if self.root is None or self.sheet_data is None:
            raise xml.damaged(f"{self.part} has no sheetData")
        self.new_rows_before(MAX_ROWS + 1)
        self.check_merges()
        for item in list(self.sheet_data):
            self.sheet_data.remove(item)
        self.sheet_data.text = None
        self.grow_dimension()
        token = "ubique-rows-" + secrets.token_hex(16)
        self.sheet_data.append(etree.Comment(token))
        data = xml.serialize(self.root)
        marker = f"<!--{token}-->".encode()
        if data.count(marker) != 1:
            raise ConversionError("the sheet could not be written back")
        return data.replace(marker, b"".join(self.out)), self.report

    def check_merges(self) -> None:
        if self.changes.area is None:
            return
        for merge in self.merges:
            overlap = merge.intersection(self.changes.area)
            if overlap is not None:
                self.check_merge(merge, overlap)

    def check_merge(self, merge: Area, overlap: Area) -> None:
        for row in range(overlap.top, overlap.bottom + 1):
            for col, value in self.changes.cells.get(row, {}).items():
                if value is not None and overlap.contains(row, col) and (row, col) != (merge.top, merge.left):
                    raise ConversionError(
                        f"{cell_name(row, col)} is inside the merged range {merge.name}, whose value lives in "
                        f"{cell_name(merge.top, merge.left)}; write the value there, and null for its other cells"
                    )

    def grow_dimension(self) -> None:
        filled = self.changes.filled()
        if self.dimension is None or filled is None:
            return
        try:
            old: Area | None = parse_area(self.dimension.get("ref") or "")
        except ValueError:
            old = None
        self.dimension.set("ref", (old.union(filled) if old else filled).name)


def rewrite_sheet(source: IO[bytes], part: str, changes: Changes, writer: CellWriter) -> tuple[bytes, Report]:
    """The sheet's XML with changes written, and what the pass saw."""
    state = Rewrite(part, changes, writer)
    for event, element in xml.stream(source, part, TAGS, events=("start", "end")):
        state.handle(event, element)
    return state.finish()


def anchor(columns: Sequence[int], cells: Mapping[int, Any], col: int, end: Any) -> Any:
    """What a new cell in column col goes before, so that a row's cells stay in column order: the first of
    the row's own cells to its right (columns: theirs, sorted), else the row's extLst (end, or None: the
    row's end). Cells added before it in the same pass are all to its left, since the pass goes left to
    right, so a row of any width costs one sort and one search per new cell."""
    index = bisect.bisect_right(columns, col)
    return cells[columns[index]] if index < len(columns) else end


def new_cell(row: Any, number: int, col: int, before: Any, style: str | None) -> Any:
    """A new <c> in row, placed before `before` (anchor), or last when it is None."""
    cell = row.makeelement(f"{{{xml.namespace(row)}}}c" if xml.namespace(row) else "c", {"r": cell_name(number, col)})
    if style is not None:
        cell.set("s", style)
    if before is None:
        row.append(cell)
    else:
        before.addprevious(cell)
    return cell


def unshare(formula: Any) -> None:
    for name in ("t", "ref", "si"):
        formula.attrib.pop(name, None)


def column_styles(cols: Any) -> list[tuple[int, int, str]]:
    found = []
    for item in xml.children(cols, "col"):
        first, last, style = item.get("min") or "", item.get("max") or "", item.get("style")
        if first.isdigit() and last.isdigit() and style:
            found.append((int(first), int(last), style))
    return found


def area_or_damage(text: str | None, part: str, what: str) -> Area:
    try:
        return parse_area(text or "")
    except ValueError:
        raise xml.damaged(f"{part} has {what} that is not a range ({text!r})") from None


def strip_declarations(data: bytes, in_scope: Mapping[str | None, str]) -> bytes:
    """A serialised row without the namespace declarations lxml repeats on it that its place in the sheet
    already has (same prefix, same namespace)."""
    end = data.index(b">")

    def keep(found: "re.Match[bytes]") -> bytes:
        prefix = found[1].decode() if found[1] else None
        return b"" if in_scope.get(prefix) == found[2].decode() else found[0]

    return _DECLARATION.sub(keep, data[:end]) + data[end:]
