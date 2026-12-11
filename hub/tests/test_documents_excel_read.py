"""read_file, read_multiple_files and get_file_info on Excel workbooks, through MCP against the real agent
and the real sandbox."""

import io
import json
import zipfile

import pytest

from conftest import fixture_bytes, put_fixture, serve_routes

SALES = [
    ["Quarterly sales", None, None, None, None, None],
    ["Region", "Q1", "Q2", "Total", None, None],
    ["North", 100, 150.5, 250.5, "#DIV/0!", True],
    ["South", 200, -50, 150, None, "inline text"],
    ["East", 0.1, 1e20, 1.0000000000000002e20, None, "Bold and plain"],
    ["Sum", 300.1, "North-South", None, None, None],
]
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def rows_of(text: str):
    """The 2D array in a read reply (its own lines, "[" to "]", or "[]")."""
    lines = text.split("\n")
    start = next(i for i, line in enumerate(lines) if line in ("[", "[]"))
    if lines[start] == "[]":
        return []
    return json.loads("\n".join(lines[start : lines.index("]", start) + 1]))


def info_lines(reply):
    return dict(line.split(": ", 1) for line in reply.text.splitlines())


# --- read_file ---------------------------------------------------------------------------------------


def test_read_file_shows_the_first_sheet_as_a_2d_array_with_its_place(hub, workspace):
    path = put_fixture(workspace, "excel/handmade.xlsx")
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error, reply.text
    assert rows_of(reply.text) == SALES
    first = reply.text.splitlines()[0]
    assert first.startswith(f'[Excel {path} on device test: sheet "Sales" (index 0 of 3:')
    assert '"Notes" (hidden)' in first
    assert "[Data in A1:F6 (6 rows, 6 columns). Showing all of it.]" in reply.text
    assert "merged ranges keep their value in the top-left cell: A1:C1" in reply.text
    assert "To read on" not in reply.text


def test_read_file_explains_formulas_dates_and_quoted_text(hub, workspace):
    path = put_fixture(workspace, "excel/handmade.xlsx")
    reply = hub.call("read_file", path=str(path), sheet="Dates")
    assert rows_of(reply.text)[:5] == [
        ["2024-03-15", "東京"],
        ["2024-03-15T12:00:00", None],
        ["18:00:00", None],
        ["36:00:00", None],
        ["'2024-01-01", None],
    ]
    assert "dates and times are ISO 8601 text" in reply.text
    assert "starts with ' " in reply.text
    assert 'options {"formulas": true}' in reply.text


def test_sheet_by_index_and_formulas_by_option(hub, workspace):
    path = put_fixture(workspace, "excel/handmade.xlsx")
    notes = hub.call("read_file", path=str(path), sheet="2")
    assert rows_of(notes.text) == [["hidden note", 2], [3, None]]
    assert 'sheet "Notes" (index 2 of 3' in notes.text
    formulas = rows_of(hub.call("read_file", path=str(path), options={"formulas": True}).text)
    assert [row[3] for row in formulas[2:5]] == ["=B3+C3", "=B4+C4", "=B5+C5"]


def test_range_selects_cells_and_may_name_the_sheet(hub, workspace):
    path = put_fixture(workspace, "excel/handmade.xlsx")
    reply = hub.call("read_file", path=str(path), range="B3:C4")
    assert rows_of(reply.text) == [[100, 150.5], [200, -50]]
    assert "Showing B3:C4." in reply.text
    named = hub.call("read_file", path=str(path), range="Dates!A1:A2")
    assert rows_of(named.text) == [["2024-03-15"], ["2024-03-15T12:00:00"]]


def test_offset_and_length_page_through_rows_and_say_how_to_go_on(hub, workspace):
    path = put_fixture(workspace, "excel/handmade.xlsx")
    reply = hub.call("read_file", path=str(path), offset=2, length=2)
    assert rows_of(reply.text) == SALES[2:4]
    assert "Showing A3:F4 (rows 3-4 of 1-6)." in reply.text
    assert f'To read on: read_file path="{path}" sheet="Sales" offset=4' in reply.text
    tail = hub.call("read_file", path=str(path), offset=-2)
    assert rows_of(tail.text) == SALES[4:]


def test_offset_and_length_are_ignored_with_a_range_and_the_reply_says_so(hub, workspace):
    path = put_fixture(workspace, "excel/handmade.xlsx")
    reply = hub.call("read_file", path=str(path), range="A1:B2", offset=3, length=1)
    assert rows_of(reply.text) == [["Quarterly sales", None], ["Region", "Q1"]]
    assert "offset and length are ignored when range is given" in reply.text


def long_book(path, rows: int = 300) -> list[list]:
    from openpyxl import Workbook

    book = Workbook()
    data = [[f"item {n}", n, n * 1.5] for n in range(1, rows + 1)]
    for row in data:
        book.active.append(row)
    book.save(path)
    return data


def test_a_small_budget_shows_fewer_rows_and_the_range_to_read_next(make_hub, real_agent, workspace):
    path = workspace / "long.xlsx"
    data = long_book(path)
    small = make_hub(real_agent, response_chars=4_000)
    reply = small.call("read_file", path=str(path), range="A1:C300")
    assert not reply.is_error, reply.text
    assert len(reply.text) <= 4_000
    rows = rows_of(reply.text)
    assert 10 < len(rows) < 300 and rows == data[: len(rows)]
    assert f'range="A{len(rows) + 1}:C300"' in reply.text
    paged = small.call("read_file", path=str(path))
    shown = rows_of(paged.text)
    assert f'sheet="Sheet" offset={len(shown)}]' in paged.text
    rest = small.call("read_file", path=str(path), offset=len(shown))
    assert rows_of(rest.text)[0] == data[len(shown)]


def test_a_page_past_the_data_says_where_the_data_is(hub, workspace):
    path = put_fixture(workspace, "excel/handmade.xlsx")
    reply = hub.call("read_file", path=str(path), offset=40)
    assert not reply.is_error
    assert rows_of(reply.text) == []
    assert "Nothing to show here: the sheet's data is in A1:F6" in reply.text


def test_an_empty_sheet_says_so(hub, workspace):
    from openpyxl import Workbook

    path = workspace / "empty.xlsx"
    Workbook().save(path)
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error
    assert 'Sheet "Sheet" holds no values.' in reply.text
    assert rows_of(reply.text) == []


def test_a_workbook_made_by_openpyxl_with_a_chart_and_a_chart_sheet(hub, workspace):
    path = put_fixture(workspace, "excel/chart_image.xlsx")
    reply = hub.call("read_file", path=str(path))
    assert rows_of(reply.text) == [["Month", "Sales"], ["Jan", 10], ["Feb", 20], ["Mar", 15]]
    assert '"Chart1" (chart sheet)' in reply.text
    chart = hub.call("read_file", path=str(path), sheet="Chart1")
    assert chart.is_error
    assert f'Cannot read {path} on device test: sheet "Chart1" is a chart sheet; it has no cells to read' in chart.text


def test_an_unknown_sheet_lists_the_sheets(hub, workspace):
    path = put_fixture(workspace, "excel/handmade.xlsx")
    reply = hub.call("read_file", path=str(path), sheet="Budget")
    assert reply.is_error
    assert 'it has no sheet "Budget"; its sheets are "Sales", "Dates", "Notes"' in reply.text


def test_an_xlsm_workbook_reads(hub, workspace):
    path = put_fixture(workspace, "excel/macro.xlsm")
    assert rows_of(hub.call("read_file", path=str(path)).text) == [["macro book", 1]]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"range": "A1:B"}, "range 'A1:B' is not a range"),
        ({"range": "Dates!A1", "sheet": "Sales"}, 'sheet is "Sales" but range names sheet "Dates"'),
        ({"options": {"formula": True}}, "read_file's options for Excel files are: formulas"),
        ({"options": {"formulas": "yes"}}, "options.formulas must be true or false"),
        ({"sheet": ""}, "sheet must name a sheet"),
        ({"offset": 1.5}, "offset must be a whole number"),
    ],
)
def test_bad_arguments_are_refused_before_the_file_is_read(hub, workspace, arguments, message):
    reply = hub.call("read_file", path=str(workspace / "missing.xlsx"), **arguments)
    assert reply.is_error
    assert message in reply.text


# --- read_multiple_files and URLs ----------------------------------------------------------------------


def test_read_multiple_files_shows_a_workbook_beside_text(hub, workspace):
    book = put_fixture(workspace, "excel/handmade.xlsx")
    notes = workspace / "notes.txt"
    notes.write_text("fine\n")
    reply = hub.call("read_multiple_files", paths=[str(book), str(notes)])
    assert not reply.is_error
    assert reply.text.startswith("Read 2 of 2 files.")
    assert f'--- {book} ---\n[Excel {book} on device test: sheet "Sales"' in reply.text
    assert rows_of(reply.text) == SALES
    assert f"--- {notes} ---\n[Reading 1 lines from start" in reply.text


def test_read_multiple_files_reports_a_damaged_workbook_inline(hub, workspace):
    book, notes = workspace / "bad.xlsx", workspace / "notes.txt"
    book.write_bytes(b"PK\x03\x04 not a workbook")
    notes.write_text("fine\n")
    reply = hub.call("read_multiple_files", paths=[str(book), str(notes)])
    assert reply.text.startswith("Read 1 of 2 files; 1 failed.")
    assert f"--- {book} ---\nError: Cannot read {book} on device test: it is not a readable Excel workbook" in reply.text


def test_a_workbook_url_is_fetched_on_the_device_and_read(hub):
    routes = {"/report": (200, XLSX, fixture_bytes("excel/handmade.xlsx"))}
    with serve_routes(routes) as base:
        reply = hub.call("read_file", path=f"{base}/report", isUrl=True, sheet="Notes")
    assert not reply.is_error, reply.text
    assert rows_of(reply.text) == [["hidden note", 2], [3, None]]


# --- get_file_info -------------------------------------------------------------------------------------


def test_get_file_info_adds_the_sheets(hub, workspace):
    path = put_fixture(workspace, "excel/handmade.xlsx")
    info = info_lines(hub.call("get_file_info", path=str(path)))
    assert info["size"] == str(path.stat().st_size)
    assert json.loads(info["sheets"]) == [
        {"name": "Sales", "rowCount": 6, "colCount": 6},
        {"name": "Dates", "rowCount": 8, "colCount": 2},
        {"name": "Notes", "rowCount": 2, "colCount": 2},
    ]
    charts = info_lines(hub.call("get_file_info", path=str(put_fixture(workspace, "excel/chart_image.xlsx"))))
    assert json.loads(charts["sheets"])[2] == {"name": "Chart1", "rowCount": 0, "colCount": 0}


def test_get_file_info_on_a_damaged_workbook_still_shows_the_file(hub, workspace):
    path = workspace / "book.xlsx"
    path.write_bytes(b"PK\x03\x04\x00")
    reply = hub.call("get_file_info", path=str(path))
    assert not reply.is_error
    info = info_lines(reply)
    assert info["type"] == "file"
    assert info["sheets"].startswith("not available (it is not a readable Excel workbook (it is not a ZIP package")


def test_get_file_info_on_a_directory_named_like_a_workbook_has_no_sheets(hub, workspace):
    path = workspace / "folder.xlsx"
    path.mkdir()
    info = info_lines(hub.call("get_file_info", path=str(path)))
    assert info["type"] == "directory"
    assert "sheets" not in info


# --- hostile files ---------------------------------------------------------------------------------------


def zip_bomb() -> bytes:
    """A workbook whose first sheet would unpack to 300 MiB of spaces (about 300 KB packed)."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(fixture_bytes("excel/handmade.xlsx"))) as old, zipfile.ZipFile(
        out, "w", zipfile.ZIP_DEFLATED
    ) as new:
        for info in old.infolist():
            if info.filename != "xl/worksheets/sheet1.xml":
                new.writestr(info, old.read(info))
        bomb = zipfile.ZipInfo("xl/worksheets/sheet1.xml")
        bomb.compress_type = zipfile.ZIP_DEFLATED
        with new.open(bomb, "w", force_zip64=True) as sheet:
            chunk = b" " * (1 << 20)
            for _ in range(300):
                sheet.write(chunk)
    return out.getvalue()


@pytest.mark.parametrize(
    ("make", "message"),
    [
        (lambda: fixture_bytes("excel/handmade.xlsx")[:3000], "it is not a ZIP package"),
        (lambda: b"name,age\nalice,30\n", "it is not a ZIP package"),
        (
            lambda: b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 500 + "EncryptionInfo".encode("utf-16-le"),
            "it is encrypted with a password",
        ),
        (zip_bomb, "its part xl/worksheets/sheet1.xml would unpack to 314,572,800 bytes; the limit is 268,435,456"),
    ],
    ids=["truncated", "text", "encrypted", "zip-bomb"],
)
def test_hostile_or_broken_workbooks_are_clear_errors(hub, workspace, make, message):
    path = workspace / "hostile.xlsx"
    path.write_bytes(make())
    reply = hub.call("read_file", path=str(path))
    assert reply.is_error
    assert f"Cannot read {path} on device test: " in reply.text
    assert message in reply.text
    assert not hub.call("list_directory", path=str(workspace)).is_error


def test_an_xml_bomb_is_refused(hub, workspace):
    lol = "".join(f'<!ENTITY l{i} "{("&l" + str(i - 1) + ";") * 10}">' for i in range(1, 10))
    bomb = (
        f'<?xml version="1.0"?><!DOCTYPE sst [<!ENTITY l0 "lol">{lol}]>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>&l9;</t></si></sst>'
    )
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(fixture_bytes("excel/handmade.xlsx"))) as old, zipfile.ZipFile(out, "w") as new:
        for info in old.infolist():
            new.writestr(info, bomb if info.filename == "xl/sharedStrings.xml" else old.read(info))
    path = workspace / "bomb.xlsx"
    path.write_bytes(out.getvalue())
    reply = hub.call("read_file", path=str(path))
    assert reply.is_error
    assert "xl/sharedStrings.xml" in reply.text
