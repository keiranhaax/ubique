"""The Excel converters called in-process (they normally run inside the sandbox worker, where coverage cannot
see them). The same behaviour is tested through MCP and the real sandbox in test_documents_excel_*.py."""

import io
import json
import zipfile

import pytest

from conftest import fixture_bytes
from ubique_hub.documents import excel_convert, excel_package
from ubique_hub.documents.types import ConversionError

READ = {"sheet": None, "area": None, "first_row": 1, "last_row": 1000, "tail": None, "formulas": False, "room": 100_000}

SALES = [
    ["Quarterly sales", None, None, None, None, None],
    ["Region", "Q1", "Q2", "Total", None, None],
    ["North", 100, 150.5, 250.5, "#DIV/0!", True],
    ["South", 200, -50, 150, None, "inline text"],
    ["East", 0.1, 1e20, 1.0000000000000002e20, None, "Bold and plain"],
    ["Sum", 300.1, "North-South", None, None, None],
]


def read(name: str, **params):
    return excel_convert.read_sheet({"book": fixture_bytes(f"excel/{name}")}, READ | params).data


def book_with(parts: dict[str, str | bytes], base: str = "handmade.xlsx") -> bytes:
    """A copy of a fixture with some parts replaced (None removes one)."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(fixture_bytes(f"excel/{base}"))) as old, zipfile.ZipFile(out, "w") as new:
        for info in old.infolist():
            if info.filename in parts:
                if parts[info.filename] is not None:
                    new.writestr(info.filename, parts[info.filename])
                continue
            new.writestr(info, old.read(info))
        for name, content in parts.items():
            if name not in old.namelist() and content is not None:
                new.writestr(name, content)
    return out.getvalue()


def sheet_xml(rows: str, extra: str = "") -> str:
    return (
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{rows}</sheetData>{extra}</worksheet>"
    )


# --- read_sheet --------------------------------------------------------------------------------------


def test_read_shows_the_used_range_of_the_first_sheet_with_cached_values():
    data = read("handmade.xlsx")
    assert data["sheets"] == [
        {"name": "Sales", "kind": "worksheet", "hidden": False},
        {"name": "Dates", "kind": "worksheet", "hidden": False},
        {"name": "Notes", "kind": "worksheet", "hidden": True},
    ]
    assert data["index"] == 0
    assert data["used"] == [1, 1, 6, 6]
    assert data["window"] == data["shown"] == [1, 1, 6, 6]
    assert data["rows"] == SALES
    assert data["merged"] == ["A1:C1"]
    assert data["cut"] == []


def test_read_with_formulas_shows_formula_text_including_shared_formulas():
    rows = read("handmade.xlsx", formulas=True)["rows"]
    assert [row[3] for row in rows[2:5]] == ["=B3+C3", "=B4+C4", "=B5+C5"]
    assert rows[2][4] == "=B3/0"
    assert rows[5][1:3] == ["=SUM(B3:B5)", '=A3&"-"&A4']
    assert rows[2][1] == 100


def test_dates_times_durations_and_texts_that_would_change_type():
    data = read("handmade.xlsx", sheet="Dates")
    assert data["index"] == 1
    assert data["rows"] == [
        ["2024-03-15", "東京"],
        ["2024-03-15T12:00:00", None],
        ["18:00:00", None],
        ["36:00:00", None],
        ["'2024-01-01", None],
        [1.5, None],
        ["'=not a formula", None],
        ["2024-03-15T06:00:00", None],
    ]


def test_sheet_by_index_and_rows_and_cells_without_r_attributes():
    data = read("handmade.xlsx", sheet="2")
    assert data["index"] == 2
    assert data["rows"] == [["hidden note", 2], [3, None]]


def test_sheet_names_match_without_case_when_no_exact_name_does():
    assert read("handmade.xlsx", sheet="dates")["index"] == 1


@pytest.mark.parametrize(
    ("sheet", "message"),
    [
        ("Missing", 'it has no sheet "Missing"; its sheets are "Sales", "Dates", "Notes"'),
        ("7", 'it has no sheet "7"; its sheets are'),
    ],
)
def test_an_unknown_sheet_lists_the_sheets(sheet, message):
    with pytest.raises(ConversionError, match=message):
        read("handmade.xlsx", sheet=sheet)


def test_an_area_selects_rows_and_columns():
    data = read("handmade.xlsx", area=[3, 2, 4, 3])
    assert data["window"] == data["shown"] == [3, 2, 4, 3]
    assert data["rows"] == [[100, 150.5], [200, -50]]
    assert data["merged"] == []


def test_an_area_past_the_data_is_clipped_to_it():
    data = read("handmade.xlsx", area=[5, 1, 200, 30])
    assert data["shown"] == [5, 1, 6, 6]


def test_rows_page_and_tail():
    assert read("handmade.xlsx", first_row=3, last_row=4)["shown"] == [3, 1, 4, 6]
    data = read("handmade.xlsx", tail=2)
    assert data["shown"] == [5, 1, 6, 6]
    assert data["rows"] == SALES[4:]


def test_a_page_past_the_data_is_empty():
    data = read("handmade.xlsx", first_row=50, last_row=60)
    assert data["used"] == [1, 1, 6, 6]
    assert data["window"] is None and data["shown"] is None and data["rows"] == []


def test_rows_stop_at_the_room():
    data = read("handmade.xlsx", room=130)
    assert data["window"] == [1, 1, 6, 6]
    top, left, bottom, right = data["shown"]
    assert (top, left, right) == (1, 1, 6) and bottom < 6
    assert len(data["rows"]) == bottom


def test_columns_are_cut_when_one_empty_row_would_not_fit():
    data = read("handmade.xlsx", room=24)
    assert data["shown"][3] < 6
    assert all(len(row) == data["shown"][3] for row in data["rows"])


def test_a_row_too_long_for_the_room_has_its_texts_cut_and_named():
    rows = "".join(
        f'<row r="{n}"><c r="A{n}" t="inlineStr"><is><t>{"x" * 5000}</t></is></c><c r="B{n}"><v>{n}</v></c></row>'
        for n in (1, 2)
    )
    book = book_with({"xl/worksheets/sheet3.xml": sheet_xml(rows)})
    data = excel_convert.read_sheet({"book": book}, READ | {"sheet": "Notes", "room": 1000}).data
    assert data["shown"] == [1, 1, 1, 2]
    assert data["cut"] == ["A1"]
    assert data["rows"][0][0].endswith("…") and len(data["rows"][0][0]) < 1000
    assert data["rows"][0][1] == 1


def test_an_empty_sheet_has_no_used_range():
    book = book_with({"xl/worksheets/sheet3.xml": sheet_xml('<row r="4" s="1" customFormat="1"/><row r="5"><c r="B5" s="1"/></row>')})
    data = excel_convert.read_sheet({"book": book}, READ | {"sheet": "Notes"}).data
    assert data["used"] is None and data["rows"] == []


def test_the_first_worksheet_is_the_default_and_chart_sheets_are_listed():
    data = read("chart_image.xlsx")
    assert data["sheets"] == [
        {"name": "Data", "kind": "worksheet", "hidden": False},
        {"name": "Other", "kind": "worksheet", "hidden": False},
        {"name": "Chart1", "kind": "chartsheet", "hidden": False},
    ]
    assert data["rows"] == [["Month", "Sales"], ["Jan", 10], ["Feb", 20], ["Mar", 15]]


def test_a_chart_sheet_has_no_cells_to_read():
    with pytest.raises(ConversionError, match='sheet "Chart1" is a chart sheet; it has no cells'):
        read("chart_image.xlsx", sheet="Chart1")


def test_a_macro_workbook_reads_like_any_other():
    assert read("macro.xlsm")["rows"] == [["macro book", 1]]


# --- book_info --------------------------------------------------------------------------------------


def test_book_info_counts_rows_and_columns_up_to_the_last_value():
    info = excel_convert.book_info({"book": fixture_bytes("excel/handmade.xlsx")}, {}).data
    assert info == {
        "sheets": [
            {"name": "Sales", "rowCount": 6, "colCount": 6},
            {"name": "Dates", "rowCount": 8, "colCount": 2},
            {"name": "Notes", "rowCount": 2, "colCount": 2},
        ]
    }
    charts = excel_convert.book_info({"book": fixture_bytes("excel/chart_image.xlsx")}, {}).data
    assert charts["sheets"][2] == {"name": "Chart1", "rowCount": 0, "colCount": 0}


# --- broken and hostile packages ---------------------------------------------------------------------


def info_error(data: bytes) -> str:
    with pytest.raises(ConversionError) as caught:
        excel_convert.book_info({"book": data}, {})
    return str(caught.value)


def test_text_and_truncated_files_are_not_workbooks():
    assert "it is not a readable Excel workbook (it is not a ZIP package" in info_error(b"just some text\n")
    whole = fixture_bytes("excel/handmade.xlsx")
    assert "it is not a readable Excel workbook (it is not a ZIP package" in info_error(whole[: len(whole) // 2])


def test_an_encrypted_workbook_and_an_old_binary_file_are_named():
    cfb = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 504
    encrypted = cfb + "EncryptionInfo".encode("utf-16-le") + b"\x00" * 64
    assert "it is encrypted with a password" in info_error(encrypted)
    assert "older binary Office file" in info_error(cfb + b"\x00" * 64)


def test_an_opendocument_spreadsheet_and_a_binary_workbook_are_named():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as ods:
        ods.writestr("mimetype", "application/vnd.oasis.opendocument.spreadsheet")
    assert "OpenDocument spreadsheet (.ods)" in info_error(out.getvalue())
    rels = fixture_bytes("excel/handmade.xlsx")
    xlsb = book_with({"_rels/.rels": excel_package_rels("xl/workbook.bin")})
    assert "binary workbook (.xlsb)" in info_error(xlsb)
    assert rels


def excel_package_rels(target: str) -> str:
    return (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        f'Target="{target}"/></Relationships>'
    )


def test_a_zip_without_a_workbook_is_not_a_workbook():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as other:
        other.writestr("readme.txt", "hello")
    assert "it has no workbook part" in info_error(out.getvalue())


def test_a_part_that_would_unpack_too_large_is_refused_by_its_declared_size(monkeypatch):
    monkeypatch.setattr(excel_package, "MAX_PART_BYTES", 1000)
    message = info_error(fixture_bytes("excel/handmade.xlsx"))
    assert "would unpack to" in message and "the limit is 1,000" in message


def test_too_many_parts_are_refused(monkeypatch):
    monkeypatch.setattr(excel_package, "MAX_ENTRIES", 5)
    assert "the limit is 5" in info_error(fixture_bytes("excel/handmade.xlsx"))


def test_an_xml_bomb_in_the_shared_strings_is_refused():
    lol = "".join(f'<!ENTITY l{i} "{("&l" + str(i - 1) + ";") * 10}">' for i in range(1, 10))
    bomb = f'<?xml version="1.0"?><!DOCTYPE sst [<!ENTITY l0 "lol">{lol}]><sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>&l9;</t></si></sst>'
    data = book_with({"xl/sharedStrings.xml": bomb})
    with pytest.raises(ConversionError, match="xl/sharedStrings.xml"):
        excel_convert.read_sheet({"book": data}, READ)


def test_malformed_sheet_xml_and_rows_out_of_order_are_damage():
    broken = book_with({"xl/worksheets/sheet1.xml": "<worksheet><sheetData><row>"})
    assert "xl/worksheets/sheet1.xml is not well-formed XML" in info_error(broken)
    unordered = book_with({"xl/worksheets/sheet1.xml": sheet_xml('<row r="5"><c r="A5"><v>1</v></c></row><row r="2"/>')})
    assert "rows out of order" in info_error(unordered)
    outside = book_with({"xl/worksheets/sheet1.xml": sheet_xml('<row r="2000000"><c><v>1</v></c></row>')})
    assert "outside the sheet" in info_error(outside)


def test_a_cell_pointing_past_the_shared_strings_is_damage():
    book = book_with({"xl/worksheets/sheet1.xml": sheet_xml('<row r="1"><c r="A1" t="s"><v>99</v></c></row>')})
    with pytest.raises(ConversionError, match="shared string 99"):
        excel_convert.read_sheet({"book": book}, READ)


def test_a_cell_at_the_far_corner_still_reads_within_the_room():
    rows = '<row r="1"><c r="A1"><v>1</v></c></row><row r="1048576"><c r="XFD1048576"><v>2</v></c></row>'
    book = book_with({"xl/worksheets/sheet1.xml": sheet_xml(rows)})
    data = excel_convert.read_sheet({"book": book}, READ).data
    assert data["used"] == [1, 1, 1048576, 16384]
    assert len(data["rows"]) >= 1 and data["rows"][0][0] == 1
    assert sum(len(excel_convert_row(r)) for r in data["rows"]) <= READ["room"]


def excel_convert_row(row):
    from ubique_hub.documents.excel_refs import row_json

    return row_json(row)


# --- edit_range, append_rows, create_book ---------------------------------------------------------------


def parts(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as book:
        return {name: book.read(name) for name in book.namelist()}


def edit(name_or_bytes, sheet, top, left, rows):
    book = name_or_bytes if isinstance(name_or_bytes, bytes) else fixture_bytes(f"excel/{name_or_bytes}")
    result = excel_convert.edit_range({"book": book}, {"sheet": sheet, "top": top, "left": left, "rows": rows})
    return result.files["book"], result.data


def read_back(data: bytes, **params):
    return excel_convert.read_sheet({"book": data}, READ | params).data["rows"]


def test_edit_changes_the_cells_and_keeps_every_other_part_byte_for_byte():
    before = parts(fixture_bytes("excel/handmade.xlsx"))
    data, report = edit("handmade.xlsx", "Sales", 3, 2, [[111, 222], [333, 444]])
    assert report == {"sheet": "Sales", "area": "B3:C4", "formulas": True, "protected": False}
    rows = read_back(data)
    assert rows[2][1:3] == [111, 222] and rows[3][1:3] == [333, 444]
    assert rows[2][0] == "North" and rows[4] == ["East", 0.1, 1e20, 1.0000000000000002e20, None, "Bold and plain"]
    after = parts(data)
    assert set(after) == set(before) - {"xl/calcChain.xml"}
    changed = {"xl/worksheets/sheet1.xml", "xl/workbook.xml", "xl/_rels/workbook.xml.rels", "[Content_Types].xml"}
    assert {name for name in after if after[name] != before[name]} == changed
    assert b'fullCalcOnLoad="1"' in after["xl/workbook.xml"]
    assert b"calcChain" not in after["[Content_Types].xml"] + after["xl/_rels/workbook.xml.rels"]
    assert after["xl/workbook.xml"].startswith(b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>')


def test_edit_writes_each_kind_of_value_and_keeps_cell_styles():
    rows = [["text", {"formula": "B3*2"}, True, {"error": "#N/A"}, {"date": "2024-03-15T00:00:00", "kind": "date"}, None]]
    data, _ = edit("handmade.xlsx", "Sales", 8, 1, [[cell for cell in rows[0]]])
    shown = read_back(data, formulas=True, area=[8, 1, 8, 6])[0]
    assert shown == ["text", "=B3*2", True, "#N/A", "2024-03-15", None]
    sheet = parts(data)["xl/worksheets/sheet1.xml"]
    assert b'<c r="A8" s="5" t="inlineStr"><is><t>text</t></is></c>' in sheet
    assert b'<c r="B8" s="5"><f>B3*2</f></c>' in sheet
    assert b'<c r="C8" s="5" t="b"><v>1</v></c><c r="D8" s="5" t="e"><v>#N/A</v></c><c r="E8" s="6">' in sheet
    assert b'<c r="F8"' not in sheet


def test_a_date_gets_a_date_format_and_the_format_is_reused():
    when = {"date": "2024-03-15T06:30:00", "kind": "datetime"}
    data, _ = edit("handmade.xlsx", "Sales", 9, 1, [[when, when, {"time": 5400.0, "kind": "time"}]])
    styles = parts(data)["xl/styles.xml"]
    assert b'<cellXfs count="7">' in styles
    assert b'<xf numFmtId="22" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/></cellXfs>' in styles
    assert read_back(data, area=[9, 1, 9, 3]) == [["2024-03-15T06:30:00", "2024-03-15T06:30:00", "01:30:00"]]
    sheet = parts(data)["xl/worksheets/sheet1.xml"]
    assert b'<c r="A9" s="6"><v>45366.270833333336</v></c><c r="B9" s="6">' in sheet
    assert b'<c r="C9" s="3"><v>0.0625</v></c>' in sheet


def test_a_date_into_a_cell_with_a_date_format_keeps_its_format():
    data, _ = edit("handmade.xlsx", "Dates", 1, 1, [[{"date": "2025-01-02T00:00:00", "kind": "date"}]])
    assert parts(data)["xl/styles.xml"] == parts(fixture_bytes("excel/handmade.xlsx"))["xl/styles.xml"]
    assert read_back(data, sheet="Dates")[0][0] == "2025-01-02"


def test_a_shared_formula_is_unshared_before_one_of_its_cells_changes():
    data, _ = edit("handmade.xlsx", "Sales", 4, 4, [[7]])
    rows = read_back(data, formulas=True)
    assert [row[3] for row in rows[2:5]] == ["=B3+C3", 7, "=B5+C5"]
    master, _ = edit("handmade.xlsx", "Sales", 3, 4, [[{"formula": "1"}]])
    assert [row[3] for row in read_back(master, formulas=True)[2:5]] == ["=1", "=B4+C4", "=B5+C5"]
    assert b'si="0"' not in parts(master)["xl/worksheets/sheet1.xml"]


def test_new_rows_and_cells_go_in_order_and_the_dimension_grows():
    data, _ = edit("handmade.xlsx", "Sales", 9, 8, [["x", "y"]])
    rows = read_back(data, area=[9, 1, 10, 9])
    assert rows == [[None, None, None, None, None, None, None, "x", "y"]]
    sheet = parts(data)["xl/worksheets/sheet1.xml"]
    assert b'<dimension ref="A1:I10"/>' in sheet
    assert sheet.index(b'<row r="8"') < sheet.index(b'<row r="9"') < sheet.index(b'<row r="10"')
    assert b"xmlns" not in sheet[sheet.index(b"<sheetData>") : sheet.index(b"</sheetData>")]


def test_cells_without_positions_get_them_before_a_cell_is_inserted():
    data, _ = edit("handmade.xlsx", "Notes", 1, 3, [["c"]])
    assert read_back(data, sheet="Notes") == [["hidden note", 2, "c"], [3, None, None]]


def test_new_cells_go_between_the_cells_of_a_row_and_before_its_extension_list():
    row = '<row r="1"><c r="B1"><v>1</v></c><c r="E1"><v>2</v></c><extLst><ext uri="{x}"/></extLst></row>'
    data, _ = edit(book_with({"xl/worksheets/sheet3.xml": sheet_xml(row)}), "Notes", 1, 1, [["a", 1, "c", "d", 2, "f"]])
    sheet = parts(data)["xl/worksheets/sheet3.xml"].decode()
    marks = ['r="A1"', 'r="B1"', 'r="C1"', 'r="D1"', 'r="E1"', 'r="F1"', "<extLst>"]
    assert [sheet.index(mark) for mark in marks] == sorted(sheet.index(mark) for mark in marks)
    assert read_back(data, sheet="Notes") == [["a", 1, "c", "d", 2, "f"]]


def test_clearing_a_cell_keeps_its_style():
    data, _ = edit("handmade.xlsx", "Sales", 1, 1, [[None]])
    sheet = parts(data)["xl/worksheets/sheet1.xml"]
    assert b'<c r="A1" s="5"/>' in sheet


@pytest.mark.parametrize(
    ("top", "left", "rows", "message"),
    [
        (1, 2, [["x"]], "B1 is inside the merged range A1:C1"),
        (2, 2, [["Quarter 1"]], 'the header row of the table "SalesTable" (A2:D5)'),
        (2, 1, [[None]], 'the header row of the table "SalesTable"'),
    ],
)
def test_edits_that_would_break_merges_or_table_headers_are_refused(top, left, rows, message):
    with pytest.raises(ConversionError, match=message.replace("(", r"\(").replace(")", r"\)")):
        edit("handmade.xlsx", "Sales", top, left, rows)


def test_a_table_header_may_be_written_unchanged_and_merged_cells_cleared():
    data, _ = edit("handmade.xlsx", "Sales", 1, 1, [["New title", None, None], ["Region", "Q1", "Q2"]])
    assert read_back(data)[0][0] == "New title"


def test_a_pivot_table_is_left_alone():
    with pytest.raises(ConversionError, match='A4 is part of the pivot table "FruitPivot" \\(A3:B5\\)'):
        edit("pivot.xlsx", "Report", 4, 1, [["Plum"]])
    data, _ = edit("pivot.xlsx", "Report", 1, 1, [["Fruit report"]])
    before, after = parts(fixture_bytes("excel/pivot.xlsx")), parts(data)
    assert all(after[name] == before[name] for name in before if "pivot" in name)


def test_an_array_formula_is_replaced_whole_or_not_at_all():
    sheet = sheet_xml('<row r="1"><c r="A1"><f t="array" ref="A1:A2">{1;2}</f><v>1</v></c></row><row r="2"><c r="A2"><v>2</v></c></row>')
    book = book_with({"xl/worksheets/sheet3.xml": sheet})
    with pytest.raises(ConversionError, match="A1:A2 holds an array formula"):
        edit(book, "Notes", 2, 1, [[5]])
    data, _ = edit(book, "Notes", 1, 1, [[5], [6]])
    assert read_back(data, sheet="Notes") == [[5], [6]]


def test_charts_images_and_chart_sheets_survive_an_edit():
    before = parts(fixture_bytes("excel/chart_image.xlsx"))
    data, report = edit("chart_image.xlsx", "Data", 2, 2, [[99]])
    after = parts(data)
    assert set(after) == set(before)
    assert {name for name in after if after[name] != before[name]} == {"xl/worksheets/sheet1.xml", "xl/workbook.xml"}
    assert read_back(data)[1] == ["Jan", 99]
    assert report["formulas"] is False


def test_macros_survive_an_edit():
    before = parts(fixture_bytes("excel/macro.xlsm"))
    data, _ = edit("macro.xlsm", None, 1, 2, [[2]])
    after = parts(data)
    assert after["xl/vbaProject.bin"] == before["xl/vbaProject.bin"]
    assert after["[Content_Types].xml"] == before["[Content_Types].xml"]
    assert read_back(data) == [["macro book", 2]]


def test_edit_refuses_chart_sheets_and_unknown_sheets():
    with pytest.raises(ConversionError, match='sheet "Chart1" is a chart sheet; it has no cells to change'):
        edit("chart_image.xlsx", "Chart1", 1, 1, [[1]])
    with pytest.raises(ConversionError, match='it has no sheet "Nope"'):
        edit("handmade.xlsx", "Nope", 1, 1, [[1]])


def test_a_protected_sheet_is_reported():
    sheet = sheet_xml('<row r="1"><c r="A1"><v>1</v></c></row>', '<sheetProtection sheet="1" objects="1"/>')
    _, report = edit(book_with({"xl/worksheets/sheet3.xml": sheet}), "Notes", 1, 1, [[2]])
    assert report["protected"] is True


def append(name_or_bytes, sheets):
    book = name_or_bytes if isinstance(name_or_bytes, bytes) else fixture_bytes(f"excel/{name_or_bytes}")
    result = excel_convert.append_rows({"book": book}, {"sheets": sheets})
    return result.files["book"], result.data


def test_append_adds_rows_below_the_data_and_creates_sheets():
    data, report = append("handmade.xlsx", [[None, [["West", 5], [], ["Extra"]]], ["Budget", [["a", 1]]]])
    assert report["written"] == [
        {"sheet": "Sales", "area": "A7:B9", "rows": 3, "created": False},
        {"sheet": "Budget", "area": "A1:B1", "rows": 1, "created": True},
    ]
    assert read_back(data, area=[7, 1, 9, 2]) == [["West", 5], [None, None], ["Extra", None]]
    assert read_back(data, sheet="Budget") == [["a", 1]]
    info = excel_convert.book_info({"book": data}, {}).data["sheets"]
    assert [sheet["name"] for sheet in info] == ["Sales", "Dates", "Notes", "Budget"]
    after = parts(data)
    assert b"/xl/worksheets/sheet4.xml" in after["[Content_Types].xml"]
    assert after["xl/tables/table1.xml"] == parts(fixture_bytes("excel/handmade.xlsx"))["xl/tables/table1.xml"]


def test_append_to_an_existing_sheet_by_name_ignoring_case_and_to_an_empty_sheet():
    data, report = append("chart_image.xlsx", [["other", [["more"]]]])
    assert report["written"][0] == {"sheet": "Other", "area": "A2", "rows": 1, "created": False}
    sheet = sheet_xml("")
    data, report = append(book_with({"xl/worksheets/sheet3.xml": sheet}), [["Notes", [[1, 2]]]])
    assert report["written"][0]["area"] == "A1:B1"


def test_append_refuses_a_chart_sheet():
    with pytest.raises(ConversionError, match='sheet "Chart1" is a chart sheet; it has no cells to append to'):
        append("chart_image.xlsx", [["Chart1", [[1]]]])


def test_append_keeps_macros():
    data, _ = append("macro.xlsm", [[None, [["next", 3]]]])
    assert parts(data)["xl/vbaProject.bin"] == parts(fixture_bytes("excel/macro.xlsm"))["xl/vbaProject.bin"]
    assert read_back(data) == [["macro book", 1], ["next", 3]]


def create(sheets, macro=False, old=None):
    inputs = {} if old is None else {"old": old}
    result = excel_convert.create_book(inputs, {"sheets": sheets, "macro": macro})
    return result.files["book"], result.data


def test_create_makes_a_workbook_with_the_sheets_in_order():
    data, report = create(
        [["Sales", [["Name", "Total"], ["a", {"formula": "1+1"}]]], ["Empty", []], ["When", [[{"date": "2024-03-15T00:00:00", "kind": "date"}]]]]
    )
    assert report["written"] == [
        {"sheet": "Sales", "area": "A1:B2", "rows": 2, "created": True},
        {"sheet": "Empty", "area": None, "rows": 0, "created": True},
        {"sheet": "When", "area": "A1", "rows": 1, "created": True},
    ]
    assert read_back(data, formulas=True) == [["Name", "Total"], ["a", "=1+1"]]
    assert read_back(data, sheet="When") == [["2024-03-15"]]
    assert [s["name"] for s in excel_convert.book_info({"book": data}, {}).data["sheets"]] == ["Sales", "Empty", "When"]


def test_create_names_a_bare_array_sheet1_and_marks_xlsm_as_macro_enabled():
    data, _ = create([[None, [[1]]]], macro=True)
    assert read_back(data, sheet="Sheet1") == [[1]]
    assert b"application/vnd.ms-excel.sheet.macroEnabled.main+xml" in parts(data)["[Content_Types].xml"]


def test_create_refuses_to_replace_a_workbook_with_macros():
    with pytest.raises(ConversionError, match="holds macros"):
        create([[None, [[1]]]], macro=True, old=fixture_bytes("excel/macro.xlsm"))
    create([[None, [[1]]]], macro=False, old=fixture_bytes("excel/handmade.xlsx"))


ENCRYPTED_BOOK = excel_package.CFB_MAGIC + bytes(64) + excel_package.ENCRYPTION_STREAM
UNCHECKED = (
    "Ubique cannot open it to rule out macros, and write_file would replace the whole workbook and drop any. "
    "Write to a new file name instead, or move this file aside (move_file) or delete it first if nothing in it "
    "is needed. It cannot be opened because "
)


@pytest.mark.parametrize(
    ("old", "reason"),
    [
        (ENCRYPTED_BOOK, "it is encrypted with a password"),
        (b"not a workbook at all", "it is not a readable Excel workbook (it is not a ZIP package"),
        (fixture_bytes("excel/macro.xlsm")[:300], "it is not a readable Excel workbook (it is not a ZIP package"),
    ],
    ids=["encrypted", "not-a-zip", "cut-short"],
)
def test_create_refuses_to_replace_a_workbook_it_cannot_check_for_macros(old, reason):
    with pytest.raises(ConversionError) as refused:
        create([[None, [[1]]]], macro=True, old=old)
    assert str(refused.value).startswith(UNCHECKED + reason)


def test_create_refuses_to_replace_a_workbook_with_macros_over_a_package_limit(monkeypatch):
    monkeypatch.setattr(excel_package, "MAX_ENTRIES", 3)
    with pytest.raises(ConversionError) as refused:
        create([[None, [[1]]]], macro=True, old=fixture_bytes("excel/macro.xlsm"))
    assert str(refused.value).startswith(UNCHECKED + "it is not a readable Excel workbook (it has ")
    assert str(refused.value).endswith("parts; the limit is 3)")


# --- which parts a change writes ------------------------------------------------------------------------

SHEET1, SHEET3 = "xl/worksheets/sheet1.xml", "xl/worksheets/sheet3.xml"
RECALC = {"xl/workbook.xml"}
"""calcPr gets fullCalcOnLoad="1", so Excel and LibreOffice recalculate on open."""
CHAIN = {"xl/_rels/workbook.xml.rels", "[Content_Types].xml"}
"""Where the dropped xl/calcChain.xml was listed: its relationship and its content type."""
NEW_SHEET = {"xl/_rels/workbook.xml.rels", "[Content_Types].xml"}
"""A new sheet's relationship and content type (its entry in the sheet list is in xl/workbook.xml)."""
DATE = {"date": "2024-03-15T00:00:00", "kind": "date"}


def written_parts(book: str, data: bytes) -> tuple[set[str], set[str], set[str]]:
    """The parts of data that differ from the fixture book: changed, removed and added."""
    before, after = parts(fixture_bytes(f"excel/{book}")), parts(data)
    changed = {name for name in before.keys() & after.keys() if before[name] != after[name]}
    return changed, set(before) - set(after), set(after) - set(before)


@pytest.mark.parametrize(
    ("book", "change", "changed", "removed", "added"),
    [
        ("chart_image.xlsx", lambda book: edit(book, "Data", 2, 2, [[5]])[0], {SHEET1} | RECALC, set(), set()),
        ("handmade.xlsx", lambda book: edit(book, "Sales", 3, 2, [[1]])[0], {SHEET1} | RECALC | CHAIN, {"xl/calcChain.xml"}, set()),
        (
            "handmade.xlsx",
            lambda book: edit(book, "Sales", 8, 1, [[DATE]])[0],
            {SHEET1, "xl/styles.xml"} | RECALC | CHAIN,
            {"xl/calcChain.xml"},
            set(),
        ),
        ("macro.xlsm", lambda book: append(book, [[None, [["x"]]]])[0], {SHEET1} | RECALC, set(), set()),
        ("handmade.xlsx", lambda book: append(book, [["Notes", [["x"]]]])[0], {SHEET3} | RECALC | CHAIN, {"xl/calcChain.xml"}, set()),
        ("chart_image.xlsx", lambda book: append(book, [["New", [["x"]]]])[0], RECALC | NEW_SHEET, set(), {SHEET3}),
    ],
    ids=["edit", "edit-with-calc-chain", "edit-with-new-date-format", "append", "append-with-calc-chain", "append-new-sheet"],
)
def test_a_change_writes_its_sheet_and_only_these_other_parts(book, change, changed, removed, added):
    """These are the parts the editor changes; every part not named here is copied byte for byte."""
    assert written_parts(book, change(book)) == (changed, removed, added)


def test_create_writes_a_whole_new_package_that_recalculates_on_open():
    data, _ = create([["A", [[1]]], ["B", [[DATE]]]], macro=True)
    written = parts(data)
    assert set(written) == {
        "[Content_Types].xml",
        "_rels/.rels",
        "docProps/app.xml",
        "docProps/core.xml",
        "xl/_rels/workbook.xml.rels",
        "xl/styles.xml",
        "xl/theme/theme1.xml",
        "xl/workbook.xml",
        "xl/worksheets/sheet1.xml",
        "xl/worksheets/sheet2.xml",
    }
    assert b'fullCalcOnLoad="1"' in written["xl/workbook.xml"]



# --- the rarer paths of scanning, editing and fitting ---------------------------------------------------


def test_a_merged_range_that_is_not_a_range_is_damage():
    sheet = sheet_xml('<row r="1"><c r="A1"><v>1</v></c></row>', '<mergeCells count="1"><mergeCell ref="nope"/></mergeCells>')
    with pytest.raises(ConversionError, match="has a merged range that is not a range"):
        excel_convert.book_info({"book": book_with({"xl/worksheets/sheet3.xml": sheet})}, {})


def test_too_many_merged_ranges_is_damage(monkeypatch):
    from ubique_hub.documents import excel_scan

    monkeypatch.setattr(excel_scan, "MAX_MERGES", 1)
    merges = '<mergeCells count="2"><mergeCell ref="A1:B1"/><mergeCell ref="A2:B2"/></mergeCells>'
    sheet = sheet_xml('<row r="1"><c r="A1"><v>1</v></c></row>', merges)
    with pytest.raises(ConversionError, match="has more than 1 merged ranges"):
        excel_convert.book_info({"book": book_with({"xl/worksheets/sheet3.xml": sheet})}, {})


def test_a_shared_formula_cell_before_its_first_cell_is_damage_when_the_group_is_touched():
    rows = (
        '<row r="1"><c r="A1"><f t="shared" si="0"/><v>1</v></c></row>'
        '<row r="2"><c r="A2"><f t="shared" si="0" ref="A1:A2">B2</f><v>2</v></c></row>'
    )
    book = book_with({"xl/worksheets/sheet3.xml": sheet_xml(rows)})
    with pytest.raises(ConversionError, match="has cells of a shared formula before its first cell"):
        edit(book, "Notes", 2, 1, [[5]])
    edit(book, "Notes", 5, 5, [[5]])


def test_a_shared_formula_that_cannot_be_copied_is_refused():
    rows = (
        '<row r="1"><c r="A1"><f t="shared" si="0" ref="A1:A2">"open</f><v>1</v></c></row>'
        '<row r="2"><c r="A2"><f t="shared" si="0"/><v>2</v></c></row>'
    )
    book = book_with({"xl/worksheets/sheet3.xml": sheet_xml(rows)})
    with pytest.raises(ConversionError, match="the shared formula at A1 cannot be copied to A2"):
        edit(book, "Notes", 1, 1, [[5]])


def test_a_table_without_a_header_row_takes_any_value():
    from ubique_hub.documents.excel_edit import Changes
    from ubique_hub.documents.excel_guards import check_table
    from ubique_hub.documents.excel_xml import parse

    table = parse(b'<table xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" ref="A1:B3" headerRowCount="0"/>', "t")
    check_table(table, Changes.block(1, 1, [["x", "y"]], whole=True), "t")


def test_cut_row_cuts_texts_evenly_then_drops_columns():
    from ubique_hub.documents.excel_view import cut_row

    row, cut = cut_row(["a" * 50, 1, "b" * 50], 40)
    assert row[1] == 1 and row[0].endswith("…") and len(row[0]) == len(row[2]) and cut == [0, 2]
    quoted, _ = cut_row(['"' * 40], 30)
    assert len(json.dumps(quoted)) <= 30
    numbers, cut = cut_row([123456789] * 10, 30)
    assert numbers == [123456789] * 2 and cut == []
