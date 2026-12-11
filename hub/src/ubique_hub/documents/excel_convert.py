"""Excel converters: the functions the hub runs in the sandbox worker (excel.py calls them through run_job).
Only the worker imports this module, so it may use lxml and openpyxl through its helpers:

- excel_package: the ZIP package, its parts and relationships, writing a changed package;
- excel_scan and excel_cells: streaming a sheet, cell values; excel_view: fitting rows to the room.

- excel_edit, excel_book and excel_guards: changing cells in place, the workbook parts that go with it,
  and what must not be written over.

read_sheet(book) -> rows of one sheet; book_info(book) -> every sheet's size; edit_range(book) -> the
book with a range written; append_rows(book) -> the book with rows added below each sheet's data (new
sheets created); create_book(old?) -> a new workbook.

Cells in params are typed by excel_typing.classify on the hub side.
"""

import io

from collections.abc import Mapping
from typing import Any

from openpyxl import Workbook

from ubique_hub.documents import excel_xml as xml
from ubique_hub.documents.excel_book import BookEdit
from ubique_hub.documents.excel_cells import Book, epoch, load_kinds, load_strings, string_indexes
from ubique_hub.documents.excel_edit import CellWriter, Changes, Report, rewrite_sheet
from ubique_hub.documents.excel_guards import check_guards
from ubique_hub.documents.excel_package import Package, Sheet, open_package
from ubique_hub.documents.excel_refs import MAX_ROWS, Area, cell_name
from ubique_hub.documents.excel_scan import Facts, scan, window_rows
from ubique_hub.documents.excel_view import display_rows, fit, row_cap, shown_columns
from ubique_hub.documents.types import ConversionError, Converted

MAX_NAMES_LISTED = 30
MAX_MERGED_SHOWN = 50


def read_sheet(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """params: sheet (name, index text or None), area ([top, left, bottom, right] or None), first_row,
    last_row, tail (rows from the end or None), formulas, room (characters for the rows' JSON)."""
    package = open_package(inputs["book"])
    sheet = cells_sheet(package, params.get("sheet"), "read")
    facts = scan(package, sheet.part)
    window = read_window(facts.used, params)
    data: dict[str, Any] = {
        "sheets": sheet_list(package),
        "index": sheet.index,
        "used": corners(facts.used),
        "window": corners(window),
        "shown": None,
        "rows": [],
        "cut": [],
        "merged": [],
    }
    if window is not None:
        data.update(view(package, sheet, window, facts, params))
    return Converted(data)


def book_info(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    package = open_package(inputs["book"])
    return Converted({"sheets": [sheet_size(package, sheet) for sheet in package.sheets]})


def sheet_size(package: Package, sheet: Sheet) -> dict[str, Any]:
    used = scan(package, sheet.part).used if sheet.kind == "worksheet" else None
    return {"name": sheet.name, "rowCount": used.bottom if used else 0, "colCount": used.right if used else 0}


# --- sheets ----------------------------------------------------------------------------------------------


def find_sheet(package: Package, name: str) -> Sheet | None:
    """By exact name, else by name ignoring case (Excel's names are unique ignoring case)."""
    exact = [sheet for sheet in package.sheets if sheet.name == name]
    folded = [sheet for sheet in package.sheets if sheet.name.casefold() == name.casefold()]
    return (exact or folded or [None])[0]


def pick_sheet(package: Package, name: str | None) -> Sheet:
    """By name (find_sheet), else by 0-based index; None: the first worksheet."""
    if name is None:
        return first_worksheet(package)
    found = find_sheet(package, name)
    if found is not None:
        return found
    if name.isascii() and name.isdigit() and int(name) < len(package.sheets):
        return package.sheets[int(name)]
    raise ConversionError(
        f'it has no sheet "{name}"; its sheets are {sheet_names(package)} (sheet takes a name or a 0-based index '
        'such as "0")'
    )


def first_worksheet(package: Package) -> Sheet:
    sheets = package.worksheets()
    if not sheets:
        raise ConversionError("it has no worksheets (no sheets with cells)")
    return sheets[0]


def cells_sheet(package: Package, name: str | None, verb: str) -> Sheet:
    """The sheet to read or change: it must be a worksheet whose part exists."""
    return usable(package, pick_sheet(package, name), verb)


def usable(package: Package, sheet: Sheet, verb: str) -> Sheet:
    if sheet.kind != "worksheet":
        raise ConversionError(f'sheet "{sheet.name}" is a {sheet.label}; it has no cells to {verb}')
    if not package.has(sheet.part):
        raise xml.damaged(f'the part of sheet "{sheet.name}" is missing')
    return sheet


def sheet_names(package: Package) -> str:
    names = ", ".join(f'"{sheet.name}"' for sheet in package.sheets[:MAX_NAMES_LISTED])
    more = len(package.sheets) - MAX_NAMES_LISTED
    return names + (f" and {more} more" if more > 0 else "")


def sheet_list(package: Package) -> list[dict[str, Any]]:
    return [{"name": sheet.name, "kind": sheet.kind, "hidden": sheet.hidden} for sheet in package.sheets]


# --- reading ---------------------------------------------------------------------------------------------


def corners(area: Area | None) -> list[int] | None:
    return None if area is None else [area.top, area.left, area.bottom, area.right]


def read_window(used: Area | None, params: Mapping[str, Any]) -> Area | None:
    """The cells asked for, within the used range: the area, the last tail rows, or rows first..last."""
    if used is None:
        return None
    if params.get("area"):
        return Area(*params["area"]).intersection(used)
    if params.get("tail"):
        return Area(max(used.top, used.bottom - params["tail"] + 1), used.left, used.bottom, used.right)
    return Area(params["first_row"], used.left, params["last_row"], used.right).intersection(used)


def view(package: Package, sheet: Sheet, window: Area, facts: Facts, params: Mapping[str, Any]) -> dict[str, Any]:
    room = params["room"]
    target = shown_columns(window, room)
    target = Area(target.top, target.left, min(target.bottom, target.top + row_cap(target.cols, room) - 1), target.right)
    raw, masters = window_rows(package, sheet.part, target)
    cells = [cell for row in raw.values() for cell in row]
    book = Book(load_kinds(package), epoch(package), load_strings(package, string_indexes(cells)), masters)
    rows, cut = fit(display_rows(raw, target, book, bool(params.get("formulas"))), room)
    shown = Area(target.top, target.left, target.top + len(rows) - 1, target.left + len(rows[0]) - 1)
    merged = [area.name for area in facts.merged if area.intersects(shown)]
    return {
        "shown": corners(shown),
        "rows": rows,
        "cut": [cell_name(shown.top, shown.left + offset) for offset in cut],
        "merged": merged[:MAX_MERGED_SHOWN],
    }


# --- changing workbooks ---------------------------------------------------------------------------------

MACROS_KEPT = (
    "it holds macros (xl/vbaProject.bin), and write_file would replace the whole workbook and drop them. To "
    "change cells, use edit_block with a range or write_file with mode append; to start over, write to a new "
    "file name"
)
MACROS_UNCHECKED = (
    "Ubique cannot open it to rule out macros, and write_file would replace the whole workbook and drop any. "
    "Write to a new file name instead, or move this file aside (move_file) or delete it first if nothing in it "
    "is needed. It cannot be opened because {reason}"
)

EMPTY_SHEET = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n<worksheet xmlns="{ns}"><dimension ref="A1"/>'
    '<sheetData/><pageMargins left="0.7" right="0.7" top="0.75" bottom="0.75" header="0.3" footer="0.3"/>'
    "</worksheet>"
)


def edit_range(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """params: sheet (or None: the first worksheet), top, left, rows (typed cells, a full rectangle)."""
    package = open_package(inputs["book"])
    sheet = cells_sheet(package, params.get("sheet"), "change")
    changes = Changes.block(params["top"], params["left"], params["rows"], whole=True)
    check_guards(package, sheet, changes)
    book = BookEdit(package)
    data, report = rewrite_sheet(package.open(sheet.part), sheet.part, changes, CellWriter(book.styles, epoch(package)))
    book.replace(sheet.part, data)
    chain = book.drop_calc_chain()
    book.full_calc_on_load()
    assert changes.area is not None
    summary = {"sheet": sheet.name, "area": changes.area.name, "formulas": report.formulas or chain, "protected": report.protected}
    return Converted(summary, {"book": book.save()})


def append_rows(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """params: sheets, [[name or None, rows], ...]: each sheet's rows go below its data, from column A; a
    name no sheet has makes a new sheet at the end."""
    package = open_package(inputs["book"])
    book = BookEdit(package)
    writer = CellWriter(book.styles, epoch(package))
    written, formulas = [], False
    for name, rows in params["sheets"]:
        entry, report = append_sheet(package, book, writer, name, rows)
        written.append(entry)
        formulas = formulas or report.formulas
    formulas = book.drop_calc_chain() or formulas
    book.full_calc_on_load()
    return Converted({"written": written, "formulas": formulas}, {"book": book.save()})


def append_sheet(package: Package, book: BookEdit, writer: CellWriter, name: str | None, rows: list[list[Any]]) -> tuple[dict[str, Any], Report]:
    sheet = append_target(package, name)
    if sheet is None:
        assert name is not None
        part = book.add_sheet(name)
        changes = Changes.block(1, 1, rows, whole=False)
        source = EMPTY_SHEET.format(ns=xml.namespace(book.tree(package.workbook, change=False))).encode()
        data, report = rewrite_sheet(io.BytesIO(source), part, changes, writer)
        book.add_part(part, data)
        return written_entry(name, changes, rows, True), report
    used = scan(package, sheet.part).used
    top = used.bottom + 1 if used else 1
    if top + len(rows) - 1 > MAX_ROWS:
        raise ConversionError(f'{len(rows):,} more rows after row {top - 1:,} of sheet "{sheet.name}" would go past Excel\'s last row')
    changes = Changes.block(top, 1, rows, whole=False)
    check_guards(package, sheet, changes)
    data, report = rewrite_sheet(package.open(sheet.part), sheet.part, changes, writer)
    book.replace(sheet.part, data)
    return written_entry(sheet.name, changes, rows, False), report


def append_target(package: Package, name: str | None) -> Sheet | None:
    """The sheet rows are appended to: the first worksheet, the sheet with that name, or None (a new one)."""
    if name is None:
        return first_worksheet(package)
    found = find_sheet(package, name)
    return None if found is None else usable(package, found, "append to")


def written_entry(name: str, changes: Changes, rows: list[list[Any]], created: bool) -> dict[str, Any]:
    return {"sheet": name, "area": changes.area.name if changes.area else None, "rows": len(rows), "created": created}


def create_book(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """params: sheets, [[name or None (Sheet1), rows], ...], and macro (the .xlsm content type). inputs may
    hold "old", the .xlsm being replaced (check_replaceable)."""
    if "old" in inputs:
        check_replaceable(inputs["old"])
    sheets = params["sheets"]
    package = open_package(skeleton([name or "Sheet1" for name, _ in sheets]))
    book = BookEdit(package)
    writer = CellWriter(book.styles, epoch(package))
    written = []
    for sheet, (_, rows) in zip(package.worksheets(), sheets):
        changes = Changes.block(1, 1, rows, whole=False)
        if changes.area is not None:
            book.replace(sheet.part, rewrite_sheet(package.open(sheet.part), sheet.part, changes, writer)[0])
        written.append(written_entry(sheet.name, changes, rows, True))
    if params.get("macro"):
        book.macro_enabled()
    return Converted({"written": written}, {"book": book.save()})


def skeleton(names: list[str]) -> bytes:
    """An empty workbook with these sheets, written by openpyxl."""
    workbook = Workbook()
    workbook.active.title = names[0]
    for name in names[1:]:
        workbook.create_sheet(name)
    out = io.BytesIO()
    workbook.save(out)
    return out.getvalue()


def check_replaceable(old: bytes) -> None:
    """A .xlsm that write_file may replace: one that opens and holds no macros. One that cannot be opened
    may hold macros all the same (encrypted, over a package limit, damaged), so it is not replaced either."""
    try:
        package = open_package(old)
    except ConversionError as e:
        raise ConversionError(MACROS_UNCHECKED.format(reason=e)) from None
    if package.has_macros():
        raise ConversionError(MACROS_KEPT)
