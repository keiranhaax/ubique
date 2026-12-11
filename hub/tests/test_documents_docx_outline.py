"""The DOCX outline and the XML view, in-process (worker side): what read_file shows for a DOCX, built from
the hand-assembled fixture (tests/fixtures/docx/report.docx, made without this code) and small documents
written here. The same functions run in the sandbox for the MCP tests in test_documents_docx.py.
"""

import io
import zipfile

import pytest

from conftest import fixture_bytes
from ubique_hub.documents import docx_convert
from ubique_hub.documents.docx_package import open_package
from ubique_hub.documents.docx_view import load_view
from ubique_hub.documents.types import ConversionError

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REPORT = fixture_bytes("docx/report.docx")


def outline(data: bytes = REPORT, start: int = 0, max_chars: int = 100_000) -> dict:
    return docx_convert.outline({"docx": data}, {"start": start, "max_chars": max_chars}).data


def page(data: bytes = REPORT, offset: int = 1, length: int = 1000, max_chars: int = 100_000) -> dict:
    return docx_convert.xml_page({"docx": data}, {"offset": offset, "length": length, "max_chars": max_chars}).data


def body_docx(body: str, extra_parts: dict[str, str] | None = None, root_extra: str = "") -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", f'<w:document xmlns:w="{W}" xmlns:r="{REL}"{root_extra}><w:body>{body}</w:body></w:document>')
        for name, text in (extra_parts or {}).items():
            z.writestr(name, text)
    return out.getvalue()


def stream(data: bytes = REPORT) -> list[str]:
    return load_view(open_package(data)).stream_lines()


# --- the outline of a real-looking document -----------------------------------------------------------------


def test_the_outline_lists_text_bearing_elements_with_their_body_index_style_and_xml_line():
    result = outline()
    texts = {index: text for index, text in result["entries"]}
    assert sorted(texts) == [0, 2, 4, 5, 6, 7, 8, 9, 10, 11, 12, 14, 15]
    lines = stream()
    for index, text in result["entries"]:
        line = int(text.split()[1][1:])
        assert lines[line - 1].lstrip().startswith(("<w:p ", "<w:p>", "<w:tbl>", "<w:sdt>")), (index, lines[line - 1])
    assert texts[0].endswith(" (Title) Quarterly Report")
    assert texts[2].endswith(" (Heading1) Summary")
    assert texts[4].endswith(" Revenue grew 12% in the third quarter.")
    assert "(" not in texts[4].split("Revenue")[0]


def test_tables_show_their_size_and_cell_text():
    table = dict(outline()["entries"])[6]
    head, *rows = table.split("\n")
    assert head.endswith(" table, 3 rows x 2 columns:")
    assert rows == ["    | Region | Revenue |", "    | North | 1,200 |", "    | South / (estimate) | 950 |"]


def test_images_show_their_relationship_part_and_alt_text_and_skip_the_svg_twin():
    entries = dict(outline()["entries"])
    assert entries[7].endswith(' [image rId8 word/media/image1.png "Test card"]')
    assert "image2.svg" not in "".join(entries.values())
    assert outline()["images"] == 1


def test_a_text_box_shows_once_although_word_stores_it_twice():
    entries = dict(outline()["entries"])
    assert entries[9].endswith(" [text box: Boxed note]Text beside the box.")


def test_tabs_breaks_links_tracked_changes_and_content_controls():
    entries = dict(outline()["entries"])
    assert entries[11].endswith(" See the project page.")
    assert entries[12].endswith(" Name:\tValue\n    second line")
    assert entries[14].endswith(" Status: new draft")
    assert entries[15].endswith(" content control: Signed: ________")


def test_the_outline_counts_and_skips_empty_paragraphs_and_section_properties():
    result = outline()
    assert {k: result[k] for k in ("elements", "paragraphs", "empty", "tables", "images")} == {
        "elements": 17,
        "paragraphs": 12,
        "empty": 1,
        "tables": 1,
        "images": 1,
    }
    assert 13 not in dict(result["entries"]) and 16 not in dict(result["entries"])


def test_headers_and_footers_come_after_the_body_with_their_xml_line():
    result = outline()
    assert result["next"] is None
    lines = stream()
    header, footer = result["headers"]
    assert header.endswith(" header (default) word/header1.xml: Company confidential")
    assert footer.endswith(" footer (default) word/footer1.xml: Page 1")
    for text, root in ((header, "<w:hdr "), (footer, "<w:ftr ")):
        line = int(text.split()[0][1:])
        assert lines[line - 1].startswith(root)
        assert lines[line - 2].startswith("<!-- word/")


def test_the_outline_stops_near_max_chars_and_says_where_to_continue():
    first = outline(max_chars=120)
    assert [index for index, _ in first["entries"]] == [0, 2, 4]
    assert first["next"] == 5 and first["headers"] == []
    rest = outline(start=first["next"])
    assert [index for index, _ in rest["entries"]][0] == 5
    assert rest["next"] is None and len(rest["headers"]) == 2


def test_a_single_huge_paragraph_is_cut_to_what_could_be_shown():
    data = body_docx(f"<w:p><w:r><w:t>{'x' * 50_000}</w:t></w:r></w:p><w:p><w:r><w:t>after</w:t></w:r></w:p>")
    result = outline(data, max_chars=1000)
    [(index, text)] = result["entries"]
    assert index == 0 and len(text) == 1001 and result["next"] == 1


def test_starting_past_the_body_lists_only_headers():
    result = outline(start=17)
    assert result["entries"] == [] and len(result["headers"]) == 2


def test_a_minimal_document_has_no_headers():
    result = outline(body_docx("<w:p><w:r><w:t>only</w:t></w:r></w:p>"))
    assert result["entries"] == [[0, "[0] L3 only"]]
    assert result["headers"] == [] and result["lines"] == 9


# --- what is not a Word document ----------------------------------------------------------------------------


def test_a_workbook_renamed_to_docx_is_not_a_word_document():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("_rels/.rels", f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r" Type="{REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>')
    with pytest.raises(ConversionError, match=r"not a Word document: its main part xl/workbook.xml holds <workbook>"):
        outline(out.getvalue())


def test_a_document_without_a_body_is_refused():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("word/document.xml", f'<w:document xmlns:w="{W}"/>')
    with pytest.raises(ConversionError, match="has no <w:body>"):
        outline(out.getvalue())


def test_strict_open_xml_is_read_too():
    strict = "http://purl.oclc.org/ooxml/wordprocessingml/main"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("word/document.xml", f'<w:document xmlns:w="{strict}"><w:body><w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Strict</w:t></w:r></w:p></w:body></w:document>')
    assert outline(out.getvalue())["entries"] == [[0, "[0] L3 (Heading1) Strict"]]


# --- the XML view, paged ----------------------------------------------------------------------------------


def test_offset_one_starts_at_the_first_line_of_the_document_xml():
    result = page(length=3)
    assert result["start"] == 1 and result["total"] == len(stream())
    assert result["lines"][0].startswith("<w:document ")
    assert result["lines"][1:] == ["  <w:body>", '    <w:p w14:paraId="1A2B3C00" w14:textId="77777777" w:rsidR="00A1B2C3" w:rsidRDefault="00A1B2C3">']


def test_the_view_lists_its_parts_and_their_lines():
    parts = page(length=1)["parts"]
    assert [p[:2] for p in parts] == [
        ["word/document.xml", "document body"],
        ["word/header1.xml", "header (default)"],
        ["word/footer1.xml", "footer (default)"],
    ]
    assert parts[0][2] == 1 and parts[1][2] == parts[0][3] + 2 and parts[2][3] == len(stream())


def test_a_negative_offset_reads_the_last_lines():
    result = page(offset=-2)
    assert result["start"] == result["total"] - 1
    assert result["lines"] == ["  </w:p>", "</w:ftr>"]


def test_an_offset_past_the_end_returns_no_lines():
    result = page(offset=10_000)
    assert result["lines"] == [] and result["start"] == 10_000


def test_pages_stop_near_max_chars():
    result = page(length=1000, max_chars=200)
    assert sum(len(line) + 1 for line in result["lines"][:-1]) <= 200
    assert len(result["lines"]) < 20


def test_a_line_longer_than_max_chars_is_cut_on_the_side_shown():
    data = body_docx(f"<w:p><w:r><w:t>{'a' * 3000}b</w:t></w:r></w:p>")
    forward = page(data, offset=5, length=1, max_chars=100)
    assert forward["lines"] == ["        <w:t>" + "a" * 88]
    assert forward["cut"] is True
    tail = page(data, offset=-3, max_chars=5)
    assert tail["lines"] == ["ument>"] and tail["start"] == 9 and tail["cut"] is True
    assert page(data, offset=1, length=2)["cut"] is False


def test_the_outline_lists_the_parts_of_the_view():
    assert outline()["parts"] == page(length=1)["parts"]


def test_header_lines_that_do_not_fit_after_the_entries_are_left_out():
    whole = outline()
    used = sum(len(text) + 1 for _, text in whole["entries"]) - 1
    header = whole["headers"][0]
    fits_one = outline(max_chars=used + 1 + len(header))
    assert fits_one["headers"] == [header] and fits_one["next"] is None
    assert outline(max_chars=used + len(header))["headers"] == []
