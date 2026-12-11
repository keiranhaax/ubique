"""Excel arguments on the hub side: what read_file, write_file and edit_block were asked for, checked and
typed before any byte moves. Standard library only (the hub process imports it).

read_file: sheet (a name or a 0-based index as text; default the first worksheet), range ("A1:D100",
"C1", "A:C", "2:10", optionally "Sheet!A1:D100"), offset and length (rows, when no range is given; a
negative offset reads the last rows), options {"formulas": true}.

edit_block: range "SheetName!A1:C10" (the sheet may be left out: the first worksheet) and content, a 2D
array with exactly one value per cell of the range (a JSON string holding that array works too).

write_file: content, a JSON 2D array (one sheet, "Sheet1") or an object of sheets {"Name": [[...]]}.

One call writes at most MAX_CELLS cells, counted over all its sheets, checked before any cell is typed.

Values are typed by excel_typing (formulas, errors, dates, a leading apostrophe for text).
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ubique_hub.documents.excel_refs import MAX_COLS, MAX_ROWS, Area, parse_area, split_sheet
from ubique_hub.documents.excel_typing import check_cell
from ubique_hub.errors import ToolInputError
from ubique_hub.files_common import whole_number

READ_OPTIONS = ("formulas",)
MAX_CELLS = 200_000
"""Most cells one write_file or edit_block call may set, counted over all the sheets of the call."""

RANGE_FORMS = 'use A1 notation such as "A1:D100", "C1" or "C1:C1", whole columns "A:C" or whole rows "2:10"'

EDIT_FORM = (
    "edit_block on an Excel file takes range, the sheet and the cells to write (\"Sheet1!A1:C3\"), and content, "
    'a 2D array with one list per row of the range and one value per column (e.g. [["H1","H2"],["R1","R2"]]); '
    "it does not take old_string, new_string or expected_replacements"
)

WRITE_FORM = (
    'write_file on an Excel file takes content as JSON: a 2D array of rows ([["Name","Age"],["Alice",30]]) for '
    'one sheet named Sheet1, or an object of sheets ({"Sales": [[...]], "Costs": [[...]]})'
)

TEXT_EDIT_ARGUMENTS = ("old_string", "new_string", "expected_replacements")
SHEET_NAME_FORBIDDEN = "[]:*?/\\"


@dataclass(frozen=True)
class ReadPlan:
    sheet: str | None
    area: Area | None
    first_row: int
    last_row: int
    tail: int | None
    formulas: bool
    length_given: bool
    ignored: bool
    """offset or length were sent with a range, and ignored."""

    def params(self, room: int) -> dict[str, Any]:
        area = None if self.area is None else [self.area.top, self.area.left, self.area.bottom, self.area.right]
        return {
            "sheet": self.sheet,
            "area": area,
            "first_row": self.first_row,
            "last_row": self.last_row,
            "tail": self.tail,
            "formulas": self.formulas,
            "room": room,
        }


def read_plan(arguments: Mapping[str, Any], default_length: int) -> ReadPlan:
    sheet = sheet_argument(arguments.get("sheet"))
    range_sheet, area = range_argument(arguments.get("range"))
    sheet = one_sheet(sheet, range_sheet)
    formulas = read_options(arguments.get("options"))
    offset = whole_number("offset", arguments.get("offset", 0))
    length = whole_number("length", arguments.get("length", default_length), minimum=1)
    if area is not None:
        ignored = offset != 0 or "length" in arguments
        return ReadPlan(sheet, area, 1, MAX_ROWS, None, formulas, False, ignored)
    if offset < 0:
        return ReadPlan(sheet, None, 1, MAX_ROWS, -offset, formulas, False, False)
    if offset >= MAX_ROWS:
        raise ToolInputError(f"offset {offset:,} is past the last row of a sheet ({MAX_ROWS:,} rows).")
    return ReadPlan(sheet, None, offset + 1, min(MAX_ROWS, offset + length), None, formulas, "length" in arguments, False)


def sheet_argument(value: Any) -> str | None:
    if value is None:
        return None
    if not value:
        raise ToolInputError('sheet must name a sheet ("Sales") or give its 0-based index as text ("0").')
    return value


def range_argument(value: Any) -> tuple[str | None, Area | None]:
    if value is None:
        return None, None
    try:
        sheet, cells = split_sheet(value)
        return sheet, parse_area(cells)
    except ValueError:
        raise ToolInputError(f"range {value!r} is not a range: {RANGE_FORMS}, optionally after a sheet name (Sales!A1:D100).") from None


def one_sheet(sheet: str | None, range_sheet: str | None) -> str | None:
    if sheet is not None and range_sheet is not None and sheet != range_sheet:
        raise ToolInputError(f'sheet is "{sheet}" but range names sheet "{range_sheet}"; give the sheet once.')
    return sheet if sheet is not None else range_sheet


def read_options(options: Any) -> bool:
    options = options or {}
    unknown = sorted(set(options) - set(READ_OPTIONS))
    if unknown:
        raise ToolInputError(
            f"read_file's options for Excel files are: formulas (true shows formulas instead of their results); "
            f"not {', '.join(unknown)}."
        )
    formulas = options.get("formulas", False)
    if not isinstance(formulas, bool):
        raise ToolInputError("options.formulas must be true or false.")
    return formulas


# --- edit_block ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class EditPlan:
    sheet: str | None
    area: Area
    rows: list[list[Any]]
    """Typed cells (excel_typing.classify), one list per row of area."""


def edit_plan(arguments: Mapping[str, Any]) -> EditPlan:
    if any(name in arguments for name in TEXT_EDIT_ARGUMENTS) or "range" not in arguments or "content" not in arguments:
        raise ToolInputError(EDIT_FORM + ".")
    sheet, area = range_argument(arguments["range"])
    assert area is not None
    content = content_value(arguments["content"])
    check_rows(content, "content")
    check_cells([content])
    rows = typed_rows(content, "content")
    check_shape(area, rows)
    return EditPlan(sheet, area, rows)


def content_value(content: Any) -> Any:
    """edit_block's content: the array itself, or a JSON string that holds it."""
    if not isinstance(content, str):
        return content
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        raise ToolInputError(f"content is text that is not JSON; {EDIT_FORM}.") from None


def check_shape(area: Area, rows: Sequence[Sequence[Any]]) -> None:
    size = f"range {area.name} is {area.rows} row{'s' * (area.rows != 1)} by {area.cols} column{'s' * (area.cols != 1)}"
    if len(rows) != area.rows:
        raise ToolInputError(f"{size}, but content has {len(rows)} row{'s' * (len(rows) != 1)}; give one list per row.")
    for number, row in enumerate(rows, 1):
        if len(row) != area.cols:
            raise ToolInputError(f"{size}, but content row {number} has {len(row)} value{'s' * (len(row) != 1)}.")


# --- write_file ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class WritePlan:
    sheets: list[tuple[str | None, list[list[Any]]]]
    """(sheet name, typed rows); the name is None for a bare 2D array."""


def write_plan(content: str) -> WritePlan:
    try:
        value = json.loads(content)
    except json.JSONDecodeError as e:
        raise ToolInputError(f"{WRITE_FORM}. This content is not JSON: {e.msg} at line {e.lineno} column {e.colno}.") from None
    sheets = write_sheets(value)
    check_cells([rows for _, _, rows in sheets])
    return WritePlan([(name, typed_rows(rows, where)) for name, where, rows in sheets])


def write_sheets(value: Any) -> list[tuple[str | None, str, list[list[Any]]]]:
    """(name, where, rows) for each sheet in write_file's content: the name (None for a bare 2D array),
    how messages name it, and its rows, a 2D array that fits in a sheet."""
    if isinstance(value, list):
        sheets = [(None, "content", value)]
    elif isinstance(value, dict) and value:
        check_unique([check_sheet_name(name) for name in value])
        sheets = [(name, f'sheet "{name}"', rows) for name, rows in value.items()]
    else:
        raise ToolInputError(f"{WRITE_FORM}.")
    for _, where, rows in sheets:
        check_rows(rows, where)
    return sheets


def check_sheet_name(name: str) -> str:
    if not 1 <= len(name) <= 31:
        raise ToolInputError(f'Excel sheet names have 1 to 31 characters; "{name}" has {len(name)}.')
    if any(char in name for char in SHEET_NAME_FORBIDDEN) or name.startswith("'") or name.endswith("'"):
        raise ToolInputError(f'"{name}" cannot be an Excel sheet name: no [ ] : * ? / \\, and no apostrophe first or last.')
    if name.casefold() == "history":
        raise ToolInputError('"History" is a sheet name Excel keeps for itself; choose another.')
    return name


def check_unique(names: Sequence[str]) -> None:
    seen: set[str] = set()
    for name in names:
        if name.casefold() in seen:
            raise ToolInputError(f'Two sheets are named "{name}"; Excel sheet names are unique, ignoring case.')
        seen.add(name.casefold())


def check_rows(value: Any, where: str) -> None:
    """value is a JSON 2D array no larger than a sheet; ToolInputError naming where it is not."""
    if not isinstance(value, list) or not all(isinstance(row, list) for row in value):
        raise ToolInputError(f"{where} must be a 2D array: a list of rows, each a list of cell values.")
    if len(value) > MAX_ROWS or any(len(row) > MAX_COLS for row in value):
        raise ToolInputError(f"{where} is larger than an Excel sheet ({MAX_ROWS:,} rows, {MAX_COLS:,} columns).")


def check_cells(sheets: Sequence[list[list[Any]]]) -> None:
    """At most MAX_CELLS cells in one call, counted over all the sheets (2D arrays) it writes."""
    cells = sum(len(row) for rows in sheets for row in rows)
    if cells <= MAX_CELLS:
        return
    many = len(sheets) > 1
    found = f"content has {cells:,} cells" + (f" in its {len(sheets)} sheets" if many else "")
    limit = f"one call writes at most {MAX_CELLS:,} cells" + (" in all" if many else "")
    raise ToolInputError(f"{found}; {limit}. Split it into several calls.")


def typed_rows(value: list[list[Any]], where: str) -> list[list[Any]]:
    """Rows of typed cells from a 2D array (check_rows); ToolInputError naming the row and cell that is wrong."""
    return [[typed_cell(cell, where, r, c) for c, cell in enumerate(row, 1)] for r, row in enumerate(value, 1)]


def typed_cell(value: Any, where: str, row: int, col: int) -> Any:
    try:
        return check_cell(value)
    except ValueError as e:
        raise ToolInputError(f"{where} row {row}, cell {col} {e}.") from None
