"""docx_reply, hub side: what the DOCX converters send back is refused unless it checks out, and the reply
branches that the MCP tests in test_documents_docx.py do not reach (long names, cut lines, huge parts lists,
notes). These are the functions docx.py calls, called the way it calls them.
"""

import pytest

from ubique_hub.documents import docx
from ubique_hub.documents.docx_reply import (
    check_edit,
    check_write,
    edit_failure,
    edited_message,
    foreign_message,
    render_outline,
    render_page,
    written_message,
)
from ubique_hub.documents.transfer import MAX_DOCUMENT_BYTES
from ubique_hub.documents.types import Converted, SandboxError
from ubique_hub.errors import ToolInputError
from ubique_hub.files_common import FileToolError

PACKAGE = b"PK\x03\x04rest of a zip"
EDITED = {"status": "edited", "replacements": 1, "where": "body", "parts": ["word/document.xml"]}
WRITTEN = {"status": "created", "paragraphs": 2, "headings": 1, "total": 2, "application": "Ubique", "styles_missing": False}
BODY = ["word/document.xml", "document body", 1, 50]


def outline_result(**changes):
    result = {
        "elements": 3,
        "paragraphs": 3,
        "empty": 0,
        "tables": 0,
        "images": 0,
        "entries": [[0, "[0] L3 one"], [1, "[1] L9 two"], [2, "[2] L15 three"]],
        "next": None,
        "headers": [],
        "lines": 50,
        "parts": [BODY],
    }
    return result | changes


def page_result(**changes):
    return {"total": 50, "start": 1, "lines": ["<w:document>", "  <w:body>"], "cut": False, "parts": [BODY]} | changes


# --- results that are refused ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "converted",
    [
        Converted(None),
        Converted({"status": "other"}),
        Converted(EDITED),
        Converted(EDITED | {"replacements": "1"}, {"docx": PACKAGE}),
        Converted(EDITED | {"where": "footnotes"}, {"docx": PACKAGE}),
        Converted(EDITED, {"docx": b"not a zip"}),
        Converted(EDITED, {"docx": PACKAGE, "other": PACKAGE}),
        Converted(EDITED, {"docx": PACKAGE + bytes(MAX_DOCUMENT_BYTES)}),
        Converted({"status": "no_match", "near": None}, {"docx": PACKAGE}),
        Converted({"status": "no_match", "near": {"part": "x", "line": "3"}}),
        Converted({"status": "count_mismatch", "found": 2, "where": "body", "extra": 1}),
    ],
)
def test_an_edit_result_that_does_not_check_out_is_refused(converted):
    with pytest.raises(SandboxError, match="The DOCX converter returned an invalid result"):
        check_edit(converted)


@pytest.mark.parametrize(
    "converted",
    [
        Converted(WRITTEN),
        Converted(WRITTEN | {"status": "foreign"}, {"docx": PACKAGE}),
        Converted(WRITTEN | {"status": "appended", "paragraphs": 0}, {"docx": PACKAGE}),
        Converted(WRITTEN | {"styles_missing": 0}, {"docx": PACKAGE}),
        Converted([WRITTEN], {"docx": PACKAGE}),
    ],
)
def test_a_write_result_that_does_not_check_out_is_refused(converted):
    with pytest.raises(SandboxError, match="invalid result"):
        check_write(converted)


def test_results_that_check_out_are_returned():
    assert check_edit(Converted(EDITED, {"docx": PACKAGE})) == (EDITED, PACKAGE)
    assert check_write(Converted(WRITTEN | {"status": "foreign"})) == (WRITTEN | {"status": "foreign"}, None)
    near = {"part": "word/document.xml", "line": 4, "similarity": 1, "found": "a", "diff": "b"}
    assert check_edit(Converted({"status": "no_match", "near": near}))[1] is None


@pytest.mark.parametrize(("offset", "spec"), [(0, "elements"), (5, "total")])
def test_read_results_that_do_not_check_out_are_refused(offset, spec):
    plan = docx.ReadPlan(offset, 10, 0)
    with pytest.raises(SandboxError):
        docx.render_read("a.docx", "test", plan, {spec: 1}, 10_000)


# --- outlines -------------------------------------------------------------------------------------------


def test_an_outline_that_would_overflow_its_room_is_cut_with_the_way_on():
    result = outline_result(entries=[[0, "[0] L3 " + "x" * 5000]])
    text = render_outline("a.docx", "test", result, 0, 2000)
    assert len(text) <= 2000
    assert 'options={"from": N}' in text


def test_headers_that_did_not_fit_are_counted_with_where_their_xml_starts():
    parts = [BODY, ["word/header1.xml", "header (default)", 52, 60], ["word/footer1.xml", "footer (default)", 62, 70]]
    result = outline_result(parts=parts, headers=["L52 header (default) word/header1.xml: Top"], lines=70, empty=2)
    text = render_outline("a.docx", "test", result, 0, 10_000)
    assert "1 header, 1 footer." in text
    assert "2 empty paragraphs are not listed. The XML has 70 lines. 1 more headers and footers did not fit; their XML starts at line 62 (read_file offset=62)." in text


def test_an_outline_from_a_later_element_says_so_and_an_empty_one_says_there_is_nothing():
    text = render_outline("a.docx", "test", outline_result(entries=[]), 2, 10_000)
    assert "Outline from body element 2.]" in text
    assert "(nothing with text from here)" in text
    assert "no headers or footers" in text


def test_options_from_at_the_end_of_the_body_is_refused():
    plan = docx.ReadPlan(0, 0, 3)
    with pytest.raises(FileToolError, match=r"options.from=3 is past the end of the body of a.docx on device test, which has 3 body elements \(indexes 0 to 2\)"):
        docx.render_read("a.docx", "test", plan, outline_result(), 10_000)


# --- XML pages -------------------------------------------------------------------------------------------


def test_a_tail_cut_by_the_response_limit_says_which_lines_did_not_fit():
    page = page_result(start=48, lines=["a", "b", "c"])
    text = render_page("a.docx", "test", page, -10, 10, 10_000)
    assert text.startswith("[XML of DOCX a.docx on device test: last 3 lines (48-50 of 50). Lines 41-47 did not fit")
    assert "read them with offset=41 and length=7." in text


def test_a_cut_line_is_explained_on_the_side_shown():
    forward = render_page("a.docx", "test", page_result(lines=["x" * 300], cut=True), 1, 5, 10_000)
    assert "Line 1 is longer than the response limit, so only its first 300 characters are shown" in forward
    tail = render_page("a.docx", "test", page_result(start=50, lines=["x" * 300], cut=True), -1, 1, 10_000)
    assert "only its last 300 characters" in tail


def test_a_page_over_many_parts_names_three_and_counts_the_rest():
    parts = [["word/document.xml", "document body", 1, 2]] + [[f"word/header{i}.xml", "header (default)", 2 * i + 2, 2 * i + 3] for i in range(1, 6)]
    page = page_result(total=13, lines=[f"line {i}" for i in range(13)], parts=parts)
    text = render_page("a.docx", "test", page, 1, 20, 10_000)
    assert "; 4-5: word/header1.xml, header (default); 6-7: word/header2.xml, header (default); and 3 more parts.]" in text


def test_a_long_part_name_from_the_document_is_shortened():
    name = "word/" + "n" * 500 + ".xml"
    text = render_page("a.docx", "test", page_result(parts=[[name, "document body", 1, 50]]), 1, 2, 10_000)
    assert "n" * 200 not in text and "..., document body." in text


# --- edit and write messages ---------------------------------------------------------------------------


def test_an_edit_in_headers_names_them_before_the_long_edit_warning():
    result = EDITED | {"where": "headers", "parts": ["word/header1.xml", "word/header2.xml", "word/footer1.xml"]}
    text = edited_message("a.docx", result, "a\nb\nc", "x", 2)
    first, warning = text.split("\n\n", 1)
    assert first == "Successfully applied 1 edit to a.docx (in word/header1.xml, word/header2.xml and word/footer1.xml: old_string is not in the body)"
    assert warning.startswith("WARNING: the search text has 3 lines")


def test_a_count_mismatch_in_headers_says_the_body_has_none():
    text = edit_failure("a.docx", 1, {"status": "count_mismatch", "found": 2, "where": "headers"})
    assert text.startswith("Expected 1 occurrence of old_string but found 2 in a.docx; nothing was changed.")
    assert text.endswith("old_string is not in the body; the 2 matches are in its headers and footers.")


def test_no_match_without_a_closest_text_says_where_it_looked():
    text = edit_failure("a.docx", 1, {"status": "no_match", "near": None})
    assert text.startswith("Search content not found in a.docx: old_string is not in the XML of its body, headers or footers.")


def test_a_document_that_names_no_program_is_still_refused_clearly():
    assert "it is a DOCX made by another program (its properties name none)" in foreign_message("a.docx", "test", "")
    assert "made by " + "W" * 117 + "..., and" in foreign_message("a.docx", "test", "W" * 300)


def test_write_messages_cover_headings_styles_and_long_content():
    assert written_message("a.docx", WRITTEN | {"headings": 0}, 2, 1000).endswith("(2 paragraphs, no headings)")
    empty = written_message("a.docx", WRITTEN | {"paragraphs": 0, "headings": 0, "total": 0}, 0, 1000)
    assert empty == "Successfully wrote a.docx as a new DOCX (no paragraphs: content has no lines with text)"
    appended = WRITTEN | {"status": "appended", "paragraphs": 1, "headings": 0, "total": 9, "styles_missing": True}
    text = written_message("a.docx", appended, 1, 1000)
    assert text.startswith("Successfully appended 1 paragraph to a.docx; its body now has 9 paragraphs. The document has no styles part")
    assert "more than fileWriteLineLimit (3)" in written_message("a.docx", WRITTEN, 5, 3)


# --- arguments -------------------------------------------------------------------------------------------


def test_no_room_for_a_docx_says_how_much_it_needs():
    with pytest.raises(FileToolError, match="a DOCX needs at least 1,210 characters here"):
        docx.content_room(docx.ReadPlan(0, 0, 0), 1000, "a.docx", "test")
    assert docx.content_room(docx.ReadPlan(1, 5, 0), 10_000, "a.docx", "test") == 10_000 - 1100 - 10


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ([1], "take only from"),
        ({"from": True}, "options.from must be a whole number"),
        ({"from": 2.5}, "options.from must be a whole number, not 2.5"),
    ],
)
def test_options_are_checked(options, message):
    with pytest.raises(ToolInputError, match=message):
        docx.read_plan({"options": options}, 1000)


def test_read_plans():
    assert docx.read_plan({}, 1000) == docx.ReadPlan(0, 0, 0)
    assert docx.read_plan({"options": {}}, 1000) == docx.ReadPlan(0, 0, 0)
    assert docx.read_plan({"options": {"from": 4.0}}, 1000) == docx.ReadPlan(0, 0, 4)
    assert docx.read_plan({"offset": 7}, 1000) == docx.ReadPlan(7, 1000, 0)
    assert docx.read_plan({"offset": -5, "length": 0}, 1000) == docx.ReadPlan(-5, 5, 0)
    assert docx.ReadPlan(-5, 5, 0).params(99) == {"offset": -5, "length": 5, "max_chars": 99}


def test_new_string_with_a_character_xml_cannot_hold_is_refused():
    with pytest.raises(ToolInputError, match=r"new_string has a character a DOCX cannot hold \(U\+001F\) on line 1"):
        docx.edit_plan({"old_string": "a", "new_string": "b\x1f"})
