"""write_file on Excel workbooks, through MCP against the real agent and the real sandbox: a new workbook
from a 2D array or an object of sheets, and rows appended below the data (new sheets made as needed)."""

import io
import json
import zipfile

import pytest
from openpyxl import load_workbook

from conftest import fixture_bytes, put_fixture
from test_documents_excel_read import info_lines, rows_of

MACRO_TYPE = b"application/vnd.ms-excel.sheet.macroEnabled.main+xml"


def parts(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as book:
        return {name: book.read(name) for name in book.namelist()}


def test_a_2d_array_makes_a_workbook_with_one_sheet(hub, workspace):
    path = workspace / "new.xlsx"
    content = '[["Name","Age","Born","Ok"],["Alice",30,"1994-05-06",true],["Total","=SUM(B2:B2)",null,false]]'
    reply = hub.call("write_file", path=str(path), content=content)
    assert not reply.is_error, reply.text
    assert reply.text.startswith(f'Successfully wrote to {path} (an Excel workbook with 1 sheet: "Sheet1", 3 rows in A1:D3)')
    assert "Its formulas get their results when the workbook is opened" in reply.text
    sheet = load_workbook(path)["Sheet1"]
    assert [cell.value for cell in sheet[2]][:2] == ["Alice", 30] and sheet["C2"].is_date
    assert sheet["B3"].value == "=SUM(B2:B2)" and sheet["D2"].value is True
    shown = rows_of(hub.call("read_file", path=str(path)).text)
    assert shown[1] == ["Alice", 30, "1994-05-06", True]


def test_an_object_makes_one_sheet_per_name_in_order(hub, workspace):
    path = workspace / "sheets.xlsx"
    reply = hub.call("write_file", path=str(path), content='{"Sales": [["a", 1], ["b", 2]], "Empty": [], "Costs": [[5]]}')
    assert not reply.is_error, reply.text
    assert '"Sales", 2 rows in A1:B2; "Empty", no rows; "Costs", 1 row in A1' in reply.text
    info = info_lines(hub.call("get_file_info", path=str(path)))
    assert info["sheets"] == (
        '[{"name": "Sales", "rowCount": 2, "colCount": 2}, {"name": "Empty", "rowCount": 0, "colCount": 0}, '
        '{"name": "Costs", "rowCount": 1, "colCount": 1}]'
    )


def test_text_that_looks_like_something_else_round_trips_with_its_apostrophe(hub, workspace):
    path = workspace / "quoted.xlsx"
    hub.call("write_file", path=str(path), content='[["\'=1+1", "\'2024-01-01", "\'#N/A", " padded "]]')
    shown = rows_of(hub.call("read_file", path=str(path)).text)
    assert shown == [["'=1+1", "'2024-01-01", "'#N/A", " padded "]]
    assert [cell.value for cell in load_workbook(path).active[1]] == ["=1+1", "2024-01-01", "#N/A", " padded "]


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("Name,Age", "This content is not JSON"),
        ('"text"', "write_file on an Excel file takes content as JSON"),
        ("[1, 2]", "content must be a 2D array"),
        ('[["a", [1]]]', "content row 1, cell 2 is a list"),
        ('{"Bad/Name": [[1]]}', '"Bad/Name" cannot be an Excel sheet name'),
        ('{"A": [[1]], "a": [[2]]}', 'Two sheets are named "a"'),
        ("[[1e400]]", "is not a finite number"),
    ],
)
def test_bad_content_is_a_clear_error_and_writes_nothing(hub, workspace, content, message):
    path = workspace / "bad.xlsx"
    reply = hub.call("write_file", path=str(path), content=content)
    assert reply.is_error and message in reply.text, reply.text
    assert not path.exists()


def test_append_adds_rows_below_the_data_and_keeps_the_rest(hub, workspace):
    path = put_fixture(workspace, "excel/chart_image.xlsx")
    before = parts(path.read_bytes())
    reply = hub.call("write_file", path=str(path), content='[["Jul", 70], ["Aug", 80]]', mode="append")
    assert not reply.is_error, reply.text
    assert f'Successfully appended to {path}: 2 rows to sheet "Data" in A5:B6.' in reply.text
    after = parts(path.read_bytes())
    assert {name for name in before if before[name] != after[name]} == {"xl/worksheets/sheet1.xml", "xl/workbook.xml"}
    sheet = load_workbook(path)["Data"]
    assert [(row[0].value, row[1].value) for row in sheet["A4:B6"]] == [("Mar", 15), ("Jul", 70), ("Aug", 80)]
    assert len(sheet._charts) == 1 and len(sheet._images) == 1


def test_append_with_sheet_names_fills_those_sheets_and_makes_missing_ones(hub, workspace):
    path = put_fixture(workspace, "excel/handmade.xlsx")
    reply = hub.call("write_file", path=str(path), content='{"notes": [["more"]], "Budget": [["a", 1]]}', mode="append")
    assert not reply.is_error, reply.text
    assert '1 row to sheet "Notes" in A3; 1 row to new sheet "Budget" in A1:B1' in reply.text
    assert rows_of(hub.call("read_file", path=str(path), sheet="Notes").text) == [["hidden note", 2], [3, None], ["more", None]]
    assert rows_of(hub.call("read_file", path=str(path), sheet="Budget").text) == [["a", 1]]
    assert load_workbook(path).sheetnames == ["Sales", "Dates", "Notes", "Budget"]


def test_append_to_a_missing_file_creates_it_and_chunked_writes_work(hub, workspace):
    path = workspace / "chunks.xlsx"
    first = hub.call("write_file", path=str(path), content='[["n"], [1]]', mode="append")
    assert not first.is_error, first.text
    assert first.text.startswith(f"Successfully wrote to {path}")
    hub.call("write_file", path=str(path), content="[[2], [3]]", mode="append")
    assert rows_of(hub.call("read_file", path=str(path)).text) == [["n"], [1], [2], [3]]
    hub.call("write_file", path=str(path), content='[["fresh"]]')
    assert rows_of(hub.call("read_file", path=str(path)).text) == [["fresh"]]


def test_append_refuses_a_chart_sheet_and_a_broken_file(hub, workspace):
    path = put_fixture(workspace, "excel/chart_image.xlsx")
    reply = hub.call("write_file", path=str(path), content='{"Chart1": [[1]]}', mode="append")
    assert reply.is_error and 'sheet "Chart1" is a chart sheet; it has no cells to append to' in reply.text
    assert path.read_bytes() == fixture_bytes("excel/chart_image.xlsx")
    broken = workspace / "broken.xlsx"
    broken.write_bytes(b"PK\x03\x04 cut short")
    reply = hub.call("write_file", path=str(broken), content="[[1]]", mode="append")
    assert reply.is_error and f"Cannot change {broken} on device test: it is not" in reply.text
    assert broken.read_bytes() == b"PK\x03\x04 cut short"


def test_a_workbook_with_macros_is_not_replaced_but_can_be_appended_to(hub, workspace):
    path = put_fixture(workspace, "excel/macro.xlsm")
    reply = hub.call("write_file", path=str(path), content="[[1]]")
    assert reply.is_error and "holds macros" in reply.text and "mode append" in reply.text
    assert path.read_bytes() == fixture_bytes("excel/macro.xlsm")
    appended = hub.call("write_file", path=str(path), content='[["next", 3]]', mode="append")
    assert not appended.is_error, appended.text
    assert parts(path.read_bytes())["xl/vbaProject.bin"] == parts(fixture_bytes("excel/macro.xlsm"))["xl/vbaProject.bin"]


def padded_macro_book(extra: int) -> bytes:
    """macro.xlsm with extra empty parts, so it is over the package's part limit but still holds its macros."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(fixture_bytes("excel/macro.xlsm"))) as old, zipfile.ZipFile(out, "w") as new:
        for info in old.infolist():
            new.writestr(info, old.read(info))
        for number in range(extra):
            new.writestr(f"pad/{number}.txt", b"")
    return out.getvalue()


UNCHECKED = (
    "Ubique cannot open it to rule out macros, and write_file would replace the whole workbook and drop any. "
    "Write to a new file name instead, or move this file aside (move_file) or delete it first if nothing in it "
    "is needed. It cannot be opened because "
)


@pytest.mark.parametrize(
    ("old", "reason"),
    [
        (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(64) + "EncryptionInfo".encode("utf-16-le"), "it is encrypted with a password"),
        (b"Name,Age\nAlice,30\n", "it is not a readable Excel workbook (it is not a ZIP package"),
        (fixture_bytes("excel/macro.xlsm")[:300], "it is not a readable Excel workbook (it is not a ZIP package"),
        (padded_macro_book(10_000), "it is not a readable Excel workbook (it has 10,009 parts; the limit is 10,000)"),
    ],
    ids=["encrypted", "not-a-zip", "cut-short", "macros-over-the-part-limit"],
)
def test_a_xlsm_that_cannot_be_checked_for_macros_is_not_replaced(hub, workspace, old, reason):
    path = workspace / "kept.xlsm"
    path.write_bytes(old)
    reply = hub.call("write_file", path=str(path), content="[[1]]")
    assert reply.is_error, reply.text
    assert f"Cannot write {path} on device test: {UNCHECKED}{reason}" in reply.text
    assert path.read_bytes() == old


@pytest.mark.parametrize(("name", "mode"), [("new.xlsx", "append"), ("new.xlsm", "append"), ("new.xlsm", "rewrite")])
def test_a_file_made_while_a_new_workbook_is_built_is_not_replaced(hub, workspace, monkeypatch, name, mode):
    from ubique_hub.documents import excel

    path = workspace / name
    real = excel.run_job

    async def meanwhile(converter, inputs, params, budget):
        result = await real(converter, inputs, params, budget)
        path.write_bytes(b"another program made this")
        return result

    monkeypatch.setattr(excel, "run_job", meanwhile)
    reply = hub.call("write_file", path=str(path), content="[[1]]", mode=mode)
    assert reply.is_error and f"{path} on device test already exists, so the hub did not overwrite it" in reply.text
    assert path.read_bytes() == b"another program made this"


def test_rewriting_a_xlsx_replaces_whatever_is_there(hub, workspace):
    path = workspace / "plain.xlsx"
    path.write_bytes(b"not a workbook")
    reply = hub.call("write_file", path=str(path), content='[["fresh"]]')
    assert not reply.is_error, reply.text
    assert rows_of(hub.call("read_file", path=str(path)).text) == [["fresh"]]


def test_the_cell_limit_counts_every_sheet_of_the_call(hub, workspace):
    path = workspace / "big.xlsx"
    over = [[1] * 1_000] * 101
    reply = hub.call("write_file", path=str(path), content=json.dumps({"A": over, "B": over}))
    assert reply.is_error
    assert "content has 202,000 cells in its 2 sheets; one call writes at most 200,000 cells in all." in reply.text
    assert not path.exists()


def test_the_most_cells_a_call_may_write_are_written_within_the_call(hub, workspace):
    """200,000 cells in rows 1,000 wide: adding a cell to a row must not cost more as the row grows."""
    path = workspace / "big.xlsx"
    half = [[1] * 1_000] * 100
    reply = hub.call("write_file", path=str(path), content=json.dumps({"A": half, "B": half}))
    assert not reply.is_error, reply.text
    assert info_lines(hub.call("get_file_info", path=str(path)))["sheets"] == (
        '[{"name": "A", "rowCount": 100, "colCount": 1000}, {"name": "B", "rowCount": 100, "colCount": 1000}]'
    )


def test_a_new_xlsm_is_marked_macro_enabled(hub, workspace):
    path = workspace / "new.xlsm"
    reply = hub.call("write_file", path=str(path), content="[[1]]")
    assert not reply.is_error, reply.text
    assert MACRO_TYPE in parts(path.read_bytes())["[Content_Types].xml"]
    assert load_workbook(path).active["A1"].value == 1
