"""The rows read_file shows, fitted to the room the hub gives (characters of the JSON array), inside the
sandbox worker. The hub checks the result again and builds the reply around it.

- Columns: as many as an all-empty row fits ("null," is 5 characters each); the rest are cut and the hub
  says how to read them.
- Rows: whole rows in order until the next would not fit.
- A first row that does not fit alone: its texts are cut evenly (each ends with "…" and the hub names the
  cells), and if that is still too long, its rightmost columns are dropped.
"""

from collections.abc import Sequence
from typing import Any

from ubique_hub.documents.excel_cells import Book, RawCell, display
from ubique_hub.documents.excel_refs import ROWS_JSON_OVERHEAD, Area, row_size

NULL_SIZE = len("null,")
CUT_MARK = "…"


def shown_columns(window: Area, room: int) -> Area:
    """window narrowed to the columns an all-empty row can show within room."""
    most = max(1, (room - ROWS_JSON_OVERHEAD - 1) // NULL_SIZE)
    return Area(window.top, window.left, window.bottom, min(window.right, window.left + most - 1))


def row_cap(cols: int, room: int) -> int:
    """The most rows of cols cells that can fit in room (each cell at least one character and a comma)."""
    return max(1, (room - ROWS_JSON_OVERHEAD) // (2 * cols + 3) + 1)


def display_rows(raw: dict[int, list[RawCell]], area: Area, book: Book, formulas: bool) -> list[list[Any]]:
    rows = []
    for number in range(area.top, area.bottom + 1):
        row: list[Any] = [None] * area.cols
        for cell in raw.get(number, ()):
            row[cell.col - area.left] = display(cell, book, formulas)
        rows.append(row)
    return rows


def fit(rows: Sequence[list[Any]], room: int) -> tuple[list[list[Any]], list[int]]:
    """The leading rows that fit in room, and the column offsets of texts cut in a lone first row."""
    kept: list[list[Any]] = []
    total = ROWS_JSON_OVERHEAD
    for row in rows:
        size = row_size(row) + (2 if kept else 0)
        if total + size > room:
            break
        kept.append(row)
        total += size
    if kept or not rows:
        return kept, []
    first, cut = cut_row(rows[0], room - ROWS_JSON_OVERHEAD)
    return [first], cut


def cut_row(row: list[Any], room: int) -> tuple[list[Any], list[int]]:
    """A row too long for room: its texts cut to one length, then its rightmost cells dropped while it is
    still too long; with the offsets of the texts cut (among the cells kept)."""
    texts = [index for index, value in enumerate(row) if isinstance(value, str)]
    cap = text_cap(row, len(texts), room)
    cut = [index for index in texts if len(row[index]) > cap]
    trimmed = drop_columns([shorten(value, cap) for value in row], room)
    return trimmed, [index for index in cut if index < len(trimmed)]


def text_cap(row: list[Any], texts: int, room: int) -> int:
    """The longest every text in row may be for the row to fit in room (0 when even that does not)."""
    bare = row_size([None if isinstance(value, str) else value for value in row])
    cap = max(0, (room - bare) // max(1, texts))
    while cap > 0 and row_size([shorten(value, cap) for value in row]) > room:
        cap = cap * 3 // 4
    return cap


def drop_columns(row: list[Any], room: int) -> list[Any]:
    while len(row) > 1 and row_size(row) > room:
        row = row[:-1]
    return row


def shorten(value: Any, cap: int) -> Any:
    return value[:cap] + CUT_MARK if isinstance(value, str) and len(value) > cap else value
