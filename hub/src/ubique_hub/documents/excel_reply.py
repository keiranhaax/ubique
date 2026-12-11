"""Excel replies on the hub side: the converters' results, checked before they are trusted (the worker parsed
a hostile file), and the text Claude sees. Standard library only.

A read reply:

    [Excel /a/book.xlsx on device vps: sheet "Sales" (index 0 of 2: "Sales", "Notes" (hidden))]
    [Data in A1:F120 (120 rows, 6 columns). Showing A1:F57 (rows 1-57 of 1-120).]
    [Cells: formulas show their last calculated results ...]
    [Here, merged ranges keep their value in the top-left cell: A1:C1.]
    [
    ["Region","Q1",...],
    ...
    ]
    [To read on: read_file path="/a/book.xlsx" sheet="Sales" offset=57]
"""

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from ubique_hub.documents.excel_args import ReadPlan
from ubique_hub.documents.excel_refs import MAX_COLS, MAX_ROWS, SHEET_KINDS, Area, column_letters, parse_area, rows_json
from ubique_hub.documents.types import SandboxError
from ubique_hub.files_common import FileToolError

BAD_RESULT = "The Excel converter returned an invalid result; nothing was shown or changed."
MAX_SHEETS_LISTED = 30

LEGEND = (
    '[Cells: formulas show their last calculated results (options {"formulas": true} shows the formulas); '
    "dates and times are ISO 8601 text; text that would otherwise be taken as a formula, a date or an error "
    "starts with ' (as typed in Excel), and writing the value back keeps it as text.]"
)

NO_ROOM = (
    "The response limit leaves no room to show {name} on device {device}: a sheet needs at least {need:,} "
    "characters here. Read it with read_file on its own, or with fewer files in read_multiple_files."
)

READ_KEYS = {"sheets", "index", "used", "window", "shown", "rows", "cut", "merged"}


def invalid() -> SandboxError:
    return SandboxError(BAD_RESULT)


@dataclass(frozen=True)
class SheetEntry:
    name: str
    kind: str
    hidden: bool

    @property
    def listed(self) -> str:
        notes = [] if self.kind == "worksheet" else [SHEET_KINDS.get(self.kind, "not a worksheet")]
        notes += ["hidden"] if self.hidden else []
        return f'"{self.name}"' + "".join(f" ({note})" for note in notes)


@dataclass(frozen=True)
class ReadResult:
    sheets: tuple[SheetEntry, ...]
    index: int
    used: Area | None
    window: Area | None
    shown: Area | None
    rows: tuple[tuple[Any, ...], ...]
    cut: tuple[str, ...]
    merged: tuple[str, ...]

    @property
    def sheet(self) -> str:
        return self.sheets[self.index].name


# --- checking what the worker returned -------------------------------------------------------------------


def expect(data: Any, keys: set[str]) -> Mapping[str, Any]:
    if not isinstance(data, dict) or set(data) != keys:
        raise invalid()
    return data


def typed(value: Any, kind: type) -> Any:
    if type(value) is not kind:
        raise invalid()
    return value


def count(value: Any, most: int) -> int:
    if type(value) is not int or not 0 <= value <= most:
        raise invalid()
    return value


def area_of(value: Any) -> Area | None:
    if value is None:
        return None
    if not isinstance(value, list) or len(value) != 4 or any(type(item) is not int for item in value):
        raise invalid()
    top, left, bottom, right = value
    if not (1 <= top <= bottom <= MAX_ROWS and 1 <= left <= right <= MAX_COLS):
        raise invalid()
    return Area(top, left, bottom, right)


def scalar(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise invalid()


def texts(value: Any) -> tuple[str, ...]:
    return tuple(typed(item, str) for item in typed(value, list))


def sheet_entry(item: Any) -> SheetEntry:
    entry = expect(item, {"name", "kind", "hidden"})
    return SheetEntry(typed(entry["name"], str), typed(entry["kind"], str), typed(entry["hidden"], bool))


def check_read(data: Any) -> ReadResult:
    raw = expect(data, READ_KEYS)
    sheets = tuple(sheet_entry(item) for item in typed(raw["sheets"], list))
    rows = tuple(tuple(scalar(cell) for cell in typed(row, list)) for row in typed(raw["rows"], list))
    result = ReadResult(
        sheets,
        count(raw["index"], len(sheets) - 1),
        area_of(raw["used"]),
        area_of(raw["window"]),
        area_of(raw["shown"]),
        rows,
        texts(raw["cut"]),
        texts(raw["merged"]),
    )
    check_places(result)
    return result


def check_places(result: ReadResult) -> None:
    """The window lies in the used range; the shown area starts at the window's corner and lies inside
    it, and the rows fill it exactly."""
    window, shown = result.window, result.shown
    check_inside(window, result.used)
    if shown is None:
        if result.rows:
            raise invalid()
        return
    check_inside(shown, window)
    assert window is not None
    if (shown.top, shown.left) != (window.top, window.left):
        raise invalid()
    if len(result.rows) != shown.rows or any(len(row) != shown.cols for row in result.rows):
        raise invalid()


def check_inside(inner: Area | None, outer: Area | None) -> None:
    if inner is not None and (outer is None or not outer.covers(inner)):
        raise invalid()


def check_info(data: Any) -> list[dict[str, Any]]:
    sheets = typed(expect(data, {"sheets"})["sheets"], list)
    return [info_entry(item) for item in sheets]


def info_entry(item: Any) -> dict[str, Any]:
    entry = expect(item, {"name", "rowCount", "colCount"})
    return {"name": typed(entry["name"], str), "rowCount": count(entry["rowCount"], MAX_ROWS), "colCount": count(entry["colCount"], MAX_COLS)}


def info_line(sheets: Sequence[Mapping[str, Any]]) -> str:
    return "sheets: " + json.dumps(list(sheets), ensure_ascii=False)


# --- the read reply --------------------------------------------------------------------------------------


def render_read(name: str, device: str, result: ReadResult, plan: ReadPlan, room: int) -> str:
    """The reply within room characters: rows are dropped from the end (and the continuation moves) when
    the converter's estimate was off."""
    text = read_text(name, device, result, plan)
    while len(text) > room and len(result.rows) > 1:
        result = drop_last_row(result)
        text = read_text(name, device, result, plan)
    if len(text) > room:
        raise FileToolError(NO_ROOM.format(name=name, device=device, need=len(text)))
    return text


def drop_last_row(result: ReadResult) -> ReadResult:
    assert result.shown is not None
    shown = replace(result.shown, bottom=result.shown.bottom - 1)
    return replace(result, shown=shown, rows=result.rows[:-1])


def read_text(name: str, device: str, result: ReadResult, plan: ReadPlan) -> str:
    lines = [title(name, device, result), place(result, plan)]
    if result.rows:
        lines.append(LEGEND)
    if result.merged:
        lines.append(f"[Here, merged ranges keep their value in the top-left cell: {', '.join(result.merged)}.]")
    if plan.ignored:
        lines.append("[offset and length are ignored when range is given.]")
    lines.append(rows_json(result.rows))
    lines += continuation(name, result, plan)
    return "\n".join(lines)


def title(name: str, device: str, result: ReadResult) -> str:
    listed = ", ".join(entry.listed for entry in result.sheets[:MAX_SHEETS_LISTED])
    more = len(result.sheets) - MAX_SHEETS_LISTED
    listed += f" and {more} more (get_file_info lists them all)" if more > 0 else ""
    return f'[Excel {name} on device {device}: sheet "{result.sheet}" (index {result.index} of {len(result.sheets)}: {listed})]'


def place(result: ReadResult, plan: ReadPlan) -> str:
    used, shown = result.used, result.shown
    if used is None:
        return f'[Sheet "{result.sheet}" holds no values.]'
    data = f"Data in {used.name} ({used.rows} rows, {used.cols} columns)"
    if shown is None:
        return f"[Nothing to show here: the sheet's data is in {used.name}, and {asked(plan)} holds none of it.]"
    return f"[{data}. Showing {shown_text(shown, used, plan)}.]"


def asked(plan: ReadPlan) -> str:
    if plan.area is not None:
        return f"range {plan.area.name}"
    return f"the last {plan.tail} rows" if plan.tail else f"rows {plan.first_row}-{plan.last_row}"


def shown_text(shown: Area, used: Area, plan: ReadPlan) -> str:
    if shown == used:
        return "all of it"
    if plan.area is not None:
        return shown.name
    return f"{shown.name} (rows {shown.top}-{shown.bottom} of {used.top}-{used.bottom})"


def continuation(name: str, result: ReadResult, plan: ReadPlan) -> list[str]:
    """How to read what is not shown: the next rows (to the window's end with a range, else to the end of
    the data), the columns cut, the texts cut."""
    shown, window, used = result.shown, result.window, result.used
    if shown is None or window is None or used is None:
        return []
    lines = []
    if shown.bottom < (window.bottom if plan.area is not None else used.bottom):
        lines.append(next_rows(name, result.sheet, shown, window, plan))
    if shown.right < window.right:
        rest = Area(shown.top, shown.right + 1, shown.bottom, window.right)
        lines.append(
            f"[Columns {column_letters(rest.left)}-{column_letters(rest.right)} are not shown; read them with "
            f'range="{rest.name}".]'
        )
    if result.cut:
        lines.append(f"[Text cut to fit, marked with …: {', '.join(result.cut)}. read_file with range set to one of these cells shows it whole.]")
    return lines


def next_rows(name: str, sheet: str, shown: Area, window: Area, plan: ReadPlan) -> str:
    head = f'[To read on: read_file path="{name}" sheet="{sheet}"'
    if plan.area is not None:
        return f'{head} range="{Area(shown.bottom + 1, window.left, window.bottom, window.right).name}"]'
    length = f" length={plan.last_row - plan.first_row + 1}" if plan.length_given else ""
    return f"{head} offset={shown.bottom}{length}]"


# --- changed workbooks -----------------------------------------------------------------------------------


def check_book(files: Mapping[str, bytes], limit: int, path: str, device: str) -> bytes:
    """The workbook a converter wrote, checked: one ZIP named "book", within the document cap."""
    book = files.get("book")
    if set(files) != {"book"} or not isinstance(book, bytes) or not book.startswith(b"PK\x03\x04"):
        raise invalid()
    if len(book) > limit:
        raise FileToolError(
            f"{path} on device {device} would grow to {len(book):,} bytes, more than the {limit:,} bytes the hub "
            "handles for a document, so nothing was written. Split the data into several workbooks."
        )
    return book


def check_area_name(value: Any) -> Area:
    try:
        return parse_area(typed(value, str))
    except ValueError:
        raise invalid() from None


@dataclass(frozen=True)
class Written:
    sheet: str
    area: str | None
    rows: int
    created: bool


def check_edit(data: Any) -> tuple[str, Area, bool, bool]:
    """edit_range's summary: (sheet, area written, formulas involved, sheet protected)."""
    raw = expect(data, {"sheet", "area", "formulas", "protected"})
    return typed(raw["sheet"], str), check_area_name(raw["area"]), typed(raw["formulas"], bool), typed(raw["protected"], bool)


def check_written(data: Any, keys: set[str]) -> tuple[list[Written], bool]:
    """create_book's or append_rows's summary: what went where, and (append) whether formulas are involved."""
    raw = expect(data, keys)
    entries = [written_entry(item) for item in typed(raw["written"], list)]
    return entries, typed(raw.get("formulas", False), bool)


def written_entry(item: Any) -> Written:
    raw = expect(item, {"sheet", "area", "rows", "created"})
    area = None if raw["area"] is None else check_area_name(raw["area"]).name
    return Written(typed(raw["sheet"], str), area, count(raw["rows"], MAX_ROWS), typed(raw["created"], bool))


RECALC = (
    "Formulas recalculate when the workbook is next opened in Excel or LibreOffice (the file asks for it). "
    "Until then read_file shows the last results saved in the file, which may not reflect this change yet, "
    "and formulas written here show as their formula text."
)
NEW_FORMULAS = (
    "Its formulas get their results when the workbook is opened in Excel or LibreOffice; until then "
    "read_file shows the formulas themselves."
)


def rows_text(rows: int) -> str:
    return f"{rows:,} row{'s' * (rows != 1)}"


def created_message(path: str, entries: list[Written], formulas: bool) -> str:
    listed = "; ".join(
        f'"{entry.sheet}", {rows_text(entry.rows)} in {entry.area}' if entry.area else f'"{entry.sheet}", no rows'
        for entry in entries
    )
    sheets = f"{len(entries)} sheet{'s' * (len(entries) != 1)}"
    text = f"Successfully wrote to {path} (an Excel workbook with {sheets}: {listed})"
    return text + ("\n\n" + NEW_FORMULAS if formulas else "")


def appended_message(path: str, entries: list[Written], formulas: bool) -> str:
    listed = "; ".join(
        f'{rows_text(entry.rows)} to {"new sheet" if entry.created else "sheet"} "{entry.sheet}"'
        + (f" in {entry.area}" if entry.area else "")
        for entry in entries
    )
    return f"Successfully appended to {path}: {listed}." + ("\n\n" + RECALC if formulas else "")


def edited_message(path: str, sheet: str, area: Area, formulas: bool, protected: bool) -> str:
    cells = area.rows * area.cols
    text = f'Successfully wrote {cells:,} cell{"s" * (cells != 1)} to {path}, sheet "{sheet}" {area.name}.'
    if protected:
        text += (
            f'\n\nNote: sheet "{sheet}" is protected in Excel. The cells were changed in the file; Excel keeps the '
            "protection, so people editing it there still need the password."
        )
    return text + ("\n\n" + RECALC if formulas else "")
