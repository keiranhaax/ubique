"""Unit tests for the Excel format's pure helpers: cell references (excel_refs), how written values are typed
and read values quoted (excel_typing), the hub-side argument parsing (excel_args) and the reply (excel_reply).
The behaviour Claude sees is tested through MCP in test_documents_excel_*.py."""

import json
import math

import pytest

from ubique_hub.documents import excel_refs as refs
from ubique_hub.documents import excel_typing as typing_
from ubique_hub.documents.excel_refs import Area

# --- excel_refs ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(("letters", "number"), [("A", 1), ("Z", 26), ("AA", 27), ("AZ", 52), ("XFD", 16384)])
def test_column_letters_and_numbers_round_trip(letters, number):
    assert refs.column_number(letters) == number
    assert refs.column_number(letters.lower()) == number
    assert refs.column_letters(number) == letters


@pytest.mark.parametrize("bad", [0, 16385, -1])
def test_column_letters_refuse_columns_outside_the_sheet(bad):
    with pytest.raises(ValueError):
        refs.column_letters(bad)


@pytest.mark.parametrize(("ref", "cell"), [("A1", (1, 1)), ("$B$7", (7, 2)), ("xfd1048576", (1048576, 16384))])
def test_parse_cell(ref, cell):
    assert refs.parse_cell(ref) == cell


@pytest.mark.parametrize("bad", ["", "A0", "A1048577", "XFE1", "1A", "A1B", "AAAA1", "A 1"])
def test_parse_cell_refuses_what_is_not_a_cell(bad):
    with pytest.raises(ValueError):
        refs.parse_cell(bad)


@pytest.mark.parametrize(
    ("text", "area"),
    [
        ("A1:D100", Area(1, 1, 100, 4)),
        ("D100:A1", Area(1, 1, 100, 4)),
        ("B2:A5", Area(2, 1, 5, 2)),
        ("C1", Area(1, 3, 1, 3)),
        ("C1:C1", Area(1, 3, 1, 3)),
        ("A:C", Area(1, 1, refs.MAX_ROWS, 3)),
        ("2:10", Area(2, 1, 10, refs.MAX_COLS)),
        (" a1:b2 ", Area(1, 1, 2, 2)),
    ],
)
def test_parse_area(text, area):
    assert refs.parse_area(text) == area


@pytest.mark.parametrize("bad", ["", "A1:", ":B2", "A1:B2:C3", "A:3", "0:2", "A1-B2", "Sheet!A1"])
def test_parse_area_refuses_other_forms(bad):
    with pytest.raises(ValueError):
        refs.parse_area(bad)


def test_area_geometry():
    area = Area(2, 2, 4, 5)
    assert (area.rows, area.cols, area.cells) == (3, 4, 12)
    assert area.name == "B2:E4"
    assert Area(3, 3, 3, 3).name == "C3"
    assert area.contains(4, 5) and not area.contains(5, 5) and not area.contains(4, 1)
    assert area.intersects(Area(4, 5, 9, 9)) and not area.intersects(Area(5, 1, 9, 9))
    assert area.intersection(Area(3, 1, 10, 3)) == Area(3, 2, 4, 3)
    assert area.intersection(Area(10, 10, 11, 11)) is None
    assert area.covers(Area(2, 2, 3, 3)) and not area.covers(Area(1, 2, 3, 3))
    assert area.union(Area(1, 6, 1, 6)) == Area(1, 2, 4, 6)


@pytest.mark.parametrize(
    ("text", "split"),
    [
        ("Sales!A1:C3", ("Sales", "A1:C3")),
        ("'My Sheet'!B2", ("My Sheet", "B2")),
        ("'It''s'!A1", ("It's", "A1")),
        ("My Sheet!A1", ("My Sheet", "A1")),
        ("A1:B2", (None, "A1:B2")),
        ("'a!b'!C3", ("a!b", "C3")),
    ],
)
def test_split_sheet(text, split):
    assert refs.split_sheet(text) == split


def test_split_sheet_refuses_an_empty_sheet_name():
    with pytest.raises(ValueError):
        refs.split_sheet("!A1")
    with pytest.raises(ValueError):
        refs.split_sheet("''!A1")


def test_rows_json_is_one_row_per_line_and_valid_json():
    import json

    text = refs.rows_json([["a", 1, None], [True, 1.5, "é\n"]])
    assert text == '[\n["a",1,null],\n[true,1.5,"é\\n"]\n]'
    assert json.loads(text) == [["a", 1, None], [True, 1.5, "é\n"]]
    assert refs.rows_json([]) == "[]"
    assert refs.row_size(["a", None]) == len('["a",null]')
    with pytest.raises(ValueError):
        refs.row_json([math.nan])


# --- excel_typing ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "typed"),
    [
        (None, None),
        (True, True),
        (3, 3),
        (2.5, 2.5),
        ("plain", "plain"),
        ("", ""),
        ("=", "="),
        ("=SUM(A1:A3)", {"formula": "SUM(A1:A3)"}),
        ("'=SUM(A1)", "=SUM(A1)"),
        ("'2024-01-01", "2024-01-01"),
        ("''quoted", "'quoted"),
        ("#N/A", {"error": "#N/A"}),
        ("#DIV/0!", {"error": "#DIV/0!"}),
        ("#SPILL!", "#SPILL!"),
        ("2024-03-15", {"date": "2024-03-15T00:00:00", "kind": "date"}),
        ("2024-03-15T14:30:00", {"date": "2024-03-15T14:30:00", "kind": "datetime"}),
        ("2024-03-15 14:30", {"date": "2024-03-15T14:30:00", "kind": "datetime"}),
        ("2024-03-15T14:30:00.250", {"date": "2024-03-15T14:30:00.250000", "kind": "datetime"}),
        ("18:00:00", {"time": 64800.0, "kind": "time"}),
        ("9:05", {"time": 32700.0, "kind": "time"}),
        ("36:00:00", {"time": 129600.0, "kind": "duration"}),
        ("00:00:01.5", {"time": 1.5, "kind": "time"}),
        ("2024-02-30", "2024-02-30"),
        ("2024-13-01", "2024-13-01"),
        ("10:61", "10:61"),
        ("12:30:75", "12:30:75"),
        ("0899-01-01", "0899-01-01"),
        ("2024-03-15T10:00:00Z", "2024-03-15T10:00:00Z"),
        ("3:1", "3:1"),
    ],
)
def test_written_values_are_typed_as_if_typed_into_excel(value, typed):
    assert typing_.classify(value) == typed


@pytest.mark.parametrize("text", ["plain", "=SUM(A1)", "'x", "2024-03-15", "18:00", "#N/A", "=", "", "#SPILL!"])
def test_quoting_a_text_makes_it_read_back_as_the_same_text(text):
    assert typing_.classify(typing_.quote(text)) == text


def test_only_texts_that_would_change_type_are_quoted():
    assert typing_.quote("plain") == "plain"
    assert typing_.quote("=x") == "'=x"
    assert typing_.quote("'x") == "''x"
    assert typing_.quote("2024-03-15") == "'2024-03-15"
    assert typing_.quote("#REF!") == "'#REF!"


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ([1], "is a list"),
        ({"a": 1}, "is an object"),
        (math.inf, "not a finite number"),
        (10**400, "too large"),
        ("x" * 32_768, "32,767"),
        ("bad\x00char", "control character"),
        ("bad￾", "control character"),
        ("=" + "A" * 8_200, "8,192"),
    ],
)
def test_check_cell_refuses_what_a_cell_cannot_hold(value, message):
    with pytest.raises(ValueError, match=message):
        typing_.check_cell(value)


def test_check_cell_accepts_tabs_and_newlines_and_returns_the_typed_value():
    assert typing_.check_cell("a\tb\nc\r") == "a\tb\nc\r"
    assert typing_.check_cell(7) == 7
    assert typing_.check_cell(10**15) == 10**15


# --- excel_reply: the converters' results are checked before they are trusted ---------------------------

from ubique_hub.documents import excel_reply as reply  # noqa: E402
from ubique_hub.documents.excel_args import read_plan  # noqa: E402
from ubique_hub.documents.types import SandboxError  # noqa: E402
from ubique_hub.files_common import FileToolError  # noqa: E402


def good_read(**changes):
    data = {
        "sheets": [{"name": "Sales", "kind": "worksheet", "hidden": False}],
        "index": 0,
        "used": [1, 1, 3, 2],
        "window": [1, 1, 3, 2],
        "shown": [1, 1, 2, 2],
        "rows": [["a", 1], ["b", 2.5]],
        "cut": [],
        "merged": [],
    }
    return data | changes


def test_a_good_read_result_is_accepted():
    result = reply.check_read(good_read())
    assert result.sheet == "Sales" and result.rows == (("a", 1), ("b", 2.5)) and result.shown == Area(1, 1, 2, 2)


@pytest.mark.parametrize(
    "data",
    [
        "not a dict",
        {"sheets": []},
        good_read(index=1),
        good_read(index=True),
        good_read(used=[1, 1, 3]),
        good_read(used=[3, 1, 1, 2]),
        good_read(used=[1, 1, 3, 20000]),
        good_read(window=[1, 1, 4, 2]),
        good_read(used=None),
        good_read(shown=None),
        good_read(window=None),
        good_read(shown=[2, 1, 3, 2]),
        good_read(shown=[1, 1, 3, 2]),
        good_read(rows=[["a", 1], ["b"]]),
        good_read(rows=[["a", 1], ["b", float("nan")]]),
        good_read(rows=[["a", 1], ["b", [2]]]),
        good_read(cut=[1]),
        good_read(sheets=[{"name": "Sales", "kind": "worksheet"}]),
        good_read(sheets=[{"name": 1, "kind": "worksheet", "hidden": False}]),
    ],
)
def test_a_bad_read_result_is_refused(data):
    with pytest.raises(SandboxError, match="invalid result"):
        reply.check_read(data)


def test_nothing_shown_is_a_valid_result():
    result = reply.check_read(good_read(window=None, shown=None, rows=[]))
    plan = read_plan({"range": "Z100"}, 10)
    text = reply.render_read("/b.xlsx", "vps", result, plan, 10_000)
    assert "Nothing to show here: the sheet's data is in A1:B3, and range Z100 holds none of it." in text
    empty = reply.check_read(good_read(used=None, window=None, shown=None, rows=[]))
    assert '[Sheet "Sales" holds no values.]' in reply.render_read("/b.xlsx", "vps", empty, read_plan({}, 10), 10_000)


def test_render_read_drops_rows_to_fit_and_refuses_when_nothing_fits():
    result = reply.check_read(good_read())
    plan = read_plan({}, 10)
    whole = reply.render_read("/b.xlsx", "vps", result, plan, 10_000)
    shorter = reply.render_read("/b.xlsx", "vps", result, plan, len(whole) - 1)
    assert '["b",2.5]' not in shorter and 'offset=1]' in shorter
    with pytest.raises(FileToolError, match="leaves no room to show /b.xlsx on device vps"):
        reply.render_read("/b.xlsx", "vps", result, plan, 100)


def test_the_reply_lists_cut_columns_cut_texts_and_many_sheets():
    sheets = [{"name": f"S{n}", "kind": "chartsheet" if n == 1 else "worksheet", "hidden": n == 2} for n in range(35)]
    data = good_read(sheets=sheets, used=[1, 1, 3, 5], window=[1, 1, 3, 5], cut=["A1"], merged=["A1:B1"])
    text = reply.render_read("/b.xlsx", "vps", reply.check_read(data), read_plan({"length": 2}, 10), 10_000)
    assert '"S1" (chart sheet), "S2" (hidden)' in text and "and 5 more (get_file_info lists them all)" in text
    assert '[Columns C-E are not shown; read them with range="C1:E2".]' in text
    assert "[Text cut to fit, marked with …: A1." in text
    assert "merged ranges keep their value in the top-left cell: A1:B1" in text
    assert 'offset=2 length=2]' in text


@pytest.mark.parametrize(
    "data",
    ["x", {"sheets": [{"name": "A", "rowCount": -1, "colCount": 1}]}, {"sheets": [{"name": "A", "rowCount": 1}]}],
)
def test_a_bad_info_result_is_refused(data):
    with pytest.raises(SandboxError):
        reply.check_info(data)


def test_check_book_takes_one_zip_within_the_cap():
    assert reply.check_book({"book": b"PK\x03\x04rest"}, 100, "/b.xlsx", "vps") == b"PK\x03\x04rest"
    for files in ({}, {"book": b"text"}, {"book": b"PK\x03\x04", "other": b""}):
        with pytest.raises(SandboxError):
            reply.check_book(files, 100, "/b.xlsx", "vps")
    with pytest.raises(FileToolError, match="would grow to 12 bytes, more than the 10 bytes"):
        reply.check_book({"book": b"PK\x03\x04" + b"x" * 8}, 10, "/b.xlsx", "vps")


def test_edit_and_write_summaries_are_checked():
    assert reply.check_edit({"sheet": "S", "area": "B2:C3", "formulas": False, "protected": True}) == ("S", Area(2, 2, 3, 3), False, True)
    written = {"written": [{"sheet": "S", "area": None, "rows": 0, "created": True}], "formulas": True}
    entries, formulas = reply.check_written(written, {"written", "formulas"})
    assert entries == [reply.Written("S", None, 0, True)] and formulas is True
    for bad in (
        {"sheet": "S", "area": "nope", "formulas": False, "protected": False},
        {"sheet": "S", "area": "A1", "formulas": 1, "protected": False},
    ):
        with pytest.raises(SandboxError):
            reply.check_edit(bad)
    with pytest.raises(SandboxError):
        reply.check_written({"written": [{"sheet": "S", "area": 3, "rows": 0, "created": True}]}, {"written"})


from ubique_hub.documents.excel_args import edit_plan, write_plan  # noqa: E402
from ubique_hub.errors import ToolInputError  # noqa: E402

HALF = [[1] * 1_000] * 101
"""101,000 cells: one of them is within the 200,000 a call may write, two are not."""


def test_write_plan_counts_the_cells_of_all_sheets_together():
    with pytest.raises(ToolInputError) as refused:
        write_plan(json.dumps({"A": HALF, "B": HALF, "C": [[1]]}))
    assert str(refused.value) == (
        "content has 202,001 cells in its 3 sheets; one call writes at most 200,000 cells in all. "
        "Split it into several calls."
    )
    assert [name for name, _ in write_plan(json.dumps({"A": HALF, "B": [[1]]})).sheets] == ["A", "B"]


def test_one_sheet_or_one_range_over_the_cell_limit_is_refused():
    big = [[1] * 1_000] * 201
    with pytest.raises(ToolInputError, match=r"^content has 201,000 cells; one call writes at most 200,000 cells. Split"):
        write_plan(json.dumps(big))
    with pytest.raises(ToolInputError, match=r"^content has 201,000 cells; one call writes at most 200,000 cells. Split"):
        edit_plan({"range": "A1:ALL201", "content": big})


def test_a_sheet_larger_than_excel_is_named_before_cells_are_counted():
    with pytest.raises(ToolInputError, match=r'^sheet "B" is larger than an Excel sheet'):
        write_plan(json.dumps({"A": HALF, "B": [[1] * 16_385]}))
    with pytest.raises(ToolInputError, match=r'^sheet "B" must be a 2D array'):
        write_plan(json.dumps({"A": HALF, "B": [1]}))


def test_the_change_messages():
    entries = [reply.Written("S", "A1:B2", 2, False), reply.Written("New", "A1", 1, True)]
    assert reply.appended_message("/b.xlsx", entries, False) == (
        'Successfully appended to /b.xlsx: 2 rows to sheet "S" in A1:B2; 1 row to new sheet "New" in A1.'
    )
    assert reply.RECALC in reply.edited_message("/b.xlsx", "S", Area(1, 1, 1, 1), True, False)
    assert reply.edited_message("/b.xlsx", "S", Area(1, 1, 1, 1), False, False) == 'Successfully wrote 1 cell to /b.xlsx, sheet "S" A1.'
