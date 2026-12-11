"""edit_block range mode on Excel workbooks, through MCP against the real agent and the real sandbox: the
cells change, every other part of the package stays byte for byte, and what cannot be written safely is
refused with the file left as it was."""

import io
import zipfile

import pytest
from openpyxl import load_workbook

from conftest import fixture_bytes, put_fixture
from test_documents_excel_read import rows_of


def parts(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as book:
        return {name: book.read(name) for name in book.namelist()}


def changed_parts(before: bytes, after: bytes) -> set[str]:
    old, new = parts(before), parts(after)
    assert set(new) <= set(old)
    return {name for name in old if old[name] != new.get(name)}


def test_edit_block_writes_a_range_and_read_file_shows_it(hub, workspace):
    path = put_fixture(workspace, "excel/handmade.xlsx")
    reply = hub.call("edit_block", file_path=str(path), range="Sales!B3:C4", content=[[111, 222], [333, "four"]])
    assert not reply.is_error, reply.text
    assert reply.text.startswith(f'Successfully wrote 4 cells to {path}, sheet "Sales" B3:C4.')
    assert "recalculate" in reply.text
    shown = rows_of(hub.call("read_file", path=str(path), range="A3:D4", options={"formulas": True}).text)
    assert shown == [["North", 111, 222, "=B3+C3"], ["South", 333, "four", "=B4+C4"]]
    assert changed_parts(fixture_bytes("excel/handmade.xlsx"), path.read_bytes()) == {
        "xl/worksheets/sheet1.xml",
        "xl/workbook.xml",
        "xl/_rels/workbook.xml.rels",
        "[Content_Types].xml",
        "xl/calcChain.xml",
    }
    book = load_workbook(path)
    assert book["Sales"]["B3"].value == 111 and book["Sales"]["C4"].value == "four"
    assert book.calculation.fullCalcOnLoad is True


def test_charts_and_images_survive_an_edit(hub, workspace):
    path = put_fixture(workspace, "excel/chart_image.xlsx")
    reply = hub.call("edit_block", file_path=str(path), range="Data!B2:B3", content=[[10], [20]])
    assert not reply.is_error, reply.text
    assert changed_parts(fixture_bytes("excel/chart_image.xlsx"), path.read_bytes()) == {
        "xl/worksheets/sheet1.xml",
        "xl/workbook.xml",
    }
    sheet = load_workbook(path)["Data"]
    assert (sheet["B2"].value, sheet["B3"].value) == (10, 20)
    assert len(sheet._charts) == 1 and len(sheet._images) == 1


def test_macros_survive_an_edit(hub, workspace):
    path = put_fixture(workspace, "excel/macro.xlsm")
    reply = hub.call("edit_block", file_path=str(path), range="Macro!A2:B2", content=[["more", 2]])
    assert not reply.is_error, reply.text
    before, after = parts(fixture_bytes("excel/macro.xlsm")), parts(path.read_bytes())
    assert after["xl/vbaProject.bin"] == before["xl/vbaProject.bin"]
    assert after["[Content_Types].xml"] == before["[Content_Types].xml"]
    assert rows_of(hub.call("read_file", path=str(path)).text) == [["macro book", 1], ["more", 2]]


def test_values_are_typed_as_if_typed_into_excel(hub, workspace):
    path = put_fixture(workspace, "excel/handmade.xlsx")
    content = [["2024-03-15", "=B3*2", "'=kept as text", "#N/A", "TRUE", True]]
    reply = hub.call("edit_block", file_path=str(path), range="Sales!A8:F8", content=content)
    assert not reply.is_error, reply.text
    shown = rows_of(hub.call("read_file", path=str(path), range="A8:F8", options={"formulas": True}).text)
    assert shown == [["2024-03-15", "=B3*2", "'=kept as text", "#N/A", "TRUE", True]]
    cells = load_workbook(path)["Sales"]["A8:F8"][0]
    assert cells[0].is_date and cells[0].value.isoformat() == "2024-03-15T00:00:00"
    assert [cell.value for cell in cells[1:]] == ["=B3*2", "=kept as text", "#N/A", "TRUE", True]


def test_content_may_be_a_json_string_and_the_sheet_may_be_quoted_or_left_out(hub, workspace):
    path = workspace / "spaces.xlsx"
    written = hub.call("write_file", path=str(path), content='{"My Sheet": [[1, 2]], "Other": [[3]]}')
    assert not written.is_error, written.text
    reply = hub.call("edit_block", file_path=str(path), range="'My Sheet'!B1:B1", content="[[20]]")
    assert not reply.is_error, reply.text
    first = hub.call("edit_block", file_path=str(path), range="A1", content=[[10]])
    assert not first.is_error, first.text
    assert rows_of(hub.call("read_file", path=str(path)).text) == [[10, 20]]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"range": "Sales!A1:B2", "content": [[1, 2]]}, "range A1:B2 is 2 rows by 2 columns, but content has 1 row"),
        ({"range": "Sales!A1:B1", "content": [[1]]}, "but content row 1 has 1 value"),
        ({"range": "Sales!A1:B1", "content": "not json"}, "content is text that is not JSON"),
        ({"range": "Sales!A1:A1", "content": [[{"a": 1}]]}, "content row 1, cell 1 is an object"),
        ({"range": "Sales!nope", "content": [[1]]}, "range 'Sales!nope' is not a range"),
        ({"old_string": "a", "new_string": "b"}, "edit_block on an Excel file takes range"),
    ],
)
def test_bad_edit_arguments_are_clear_errors_and_change_nothing(hub, workspace, arguments, message):
    path = put_fixture(workspace, "excel/handmade.xlsx")
    reply = hub.call("edit_block", file_path=str(path), **arguments)
    assert reply.is_error and message in reply.text
    assert path.read_bytes() == fixture_bytes("excel/handmade.xlsx")


@pytest.mark.parametrize(
    ("fixture", "cells", "content", "message"),
    [
        ("handmade.xlsx", "Sales!B1:B1", [["x"]], "B1 is inside the merged range A1:C1"),
        ("handmade.xlsx", "Sales!B2:B2", [["Quarter 1"]], 'in the header row of the table "SalesTable" (A2:D5)'),
        ("pivot.xlsx", "Report!A4:A4", [["Plum"]], 'A4 is part of the pivot table "FruitPivot" (A3:B5)'),
        ("chart_image.xlsx", "Chart1!A1:A1", [[1]], 'sheet "Chart1" is a chart sheet; it has no cells to change'),
        ("handmade.xlsx", "Nope!A1:A1", [[1]], 'it has no sheet "Nope"; its sheets are "Sales", "Dates", "Notes"'),
    ],
)
def test_edits_that_would_break_the_workbook_are_refused(hub, workspace, fixture, cells, content, message):
    path = put_fixture(workspace, f"excel/{fixture}")
    reply = hub.call("edit_block", file_path=str(path), range=cells, content=content)
    assert reply.is_error
    assert f"Cannot change {path} on device test: " in reply.text and message in reply.text
    assert path.read_bytes() == fixture_bytes(f"excel/{fixture}")


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"not a workbook", "it is not a ZIP package"),
        (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 500 + "EncryptionInfo".encode("utf-16-le"), "it is encrypted with a password"),
    ],
)
def test_broken_workbooks_are_not_changed(hub, workspace, data, message):
    path = workspace / "broken.xlsx"
    path.write_bytes(data)
    reply = hub.call("edit_block", file_path=str(path), range="A1:A1", content=[[1]])
    assert reply.is_error and message in reply.text
    assert path.read_bytes() == data


def test_a_workbook_changed_during_the_edit_is_not_overwritten(hub, workspace, monkeypatch):
    from ubique_hub.documents import excel

    path = put_fixture(workspace, "excel/handmade.xlsx")
    real = excel.run_job

    async def meddle(*args, **kwargs):
        result = await real(*args, **kwargs)
        path.write_bytes(fixture_bytes("excel/macro.xlsm"))
        return result

    monkeypatch.setattr(excel, "run_job", meddle)
    reply = hub.call("edit_block", file_path=str(path), range="Sales!B3:B3", content=[[1]])
    assert reply.is_error and "changed after the hub read it" in reply.text
    assert path.read_bytes() == fixture_bytes("excel/macro.xlsm")


def test_a_protected_sheet_is_named_in_the_reply(hub, workspace):
    from openpyxl import Workbook

    path = workspace / "locked.xlsx"
    book = Workbook()
    book.active["A1"] = 1
    book.active.protection.sheet = True
    book.save(path)
    reply = hub.call("edit_block", file_path=str(path), range="A1:A1", content=[[2]])
    assert not reply.is_error, reply.text
    assert 'sheet "Sheet" is protected in Excel' in reply.text
