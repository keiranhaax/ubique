"""DOCX through MCP: read_file, read_multiple_files, edit_block and write_file against the real temporary
agent, with every conversion in the real sandbox. The fixture tests/fixtures/docx/report.docx was assembled
by hand from Word-style parts (see the README there), not by this code.
"""

import io
import re
import zipfile

import pytest

from conftest import fixture_bytes, put_fixture, serve_routes

REPORT = fixture_bytes("docx/report.docx")
MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def zip_parts(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {name: z.read(name) for name in z.namelist()}


def make_docx(parts: dict[str, bytes | str]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            z.writestr(name, data)
    return out.getvalue()


W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def body_xml(body: str) -> str:
    return f'<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'


def para(text: str) -> str:
    return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"


# --- read_file: the outline ---------------------------------------------------------------------------------


def test_read_file_shows_the_outline_with_indexes_styles_tables_images_and_headers(hub, workspace):
    path = put_fixture(workspace, "docx/report.docx")
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error, reply.text
    text = reply.text
    assert text.startswith(f"[DOCX {path} on device test: 17 body elements (12 paragraphs, 1 table, 1 image); 1 header, 1 footer.]")
    assert "\n[0] L3 (Title) Quarterly Report\n" in text
    assert "\n[6] L52 table, 3 rows x 2 columns:\n    | Region | Revenue |\n" in text
    assert '[7] L140 [image rId8 word/media/image1.png "Test card"]' in text
    assert "[9] L199 [text box: Boxed note]Text beside the box." in text
    assert "Headers and footers (edit_block looks in them when old_string is not in the body):" in text
    assert "L357 header (default) word/header1.xml: Company confidential" in text
    assert "1 empty paragraph is not listed" in text
    assert "Stopped" not in text


def test_offset_zero_gives_the_outline_whatever_the_length(hub, workspace):
    path = put_fixture(workspace, "docx/report.docx")
    reply = hub.call("read_file", path=str(path), offset=0, length=3)
    assert "[0] L3 (Title) Quarterly Report" in reply.text


def test_a_long_outline_stops_at_the_budget_and_continues_with_options_from(make_hub, real_agent, workspace):
    hub = make_hub(real_agent, response_chars=1500)
    path = workspace / "long.docx"
    path.write_bytes(make_docx({"word/document.xml": body_xml("".join(para(f"Paragraph number {i}") for i in range(200)))}))
    seen: list[int] = []
    options = None
    for _ in range(40):
        arguments = {"path": str(path)} | ({"options": options} if options else {})
        reply = hub.call("read_file", **arguments)
        assert not reply.is_error, reply.text
        assert len(reply.text) <= 1500
        seen += [int(i) for i in re.findall(r"^\[(\d+)\] L\d+ ", reply.text, re.M)]
        found = re.search(r'Call read_file with offset=0 and options=\{"from": (\d+)\} to continue', reply.text)
        if not found:
            break
        options = {"from": int(found[1])}
    assert seen == list(range(200))


def test_options_from_past_the_body_is_an_error(hub, workspace):
    path = put_fixture(workspace, "docx/report.docx")
    reply = hub.call("read_file", path=str(path), options={"from": 18})
    assert reply.is_error
    assert "options.from=18 is past the end" in reply.text and "17 body elements" in reply.text


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"options": {"page": 2}}, "read_file's options for a DOCX take only from"),
        ({"options": {"from": -1}}, "options.from must be at least 0"),
        ({"options": {"from": "3"}}, "options.from must be a whole number"),
        ({"options": {"from": 2}, "offset": 5}, "options.from continues the outline (offset=0)"),
        ({"offset": 1.5}, "offset must be a whole number"),
        ({"offset": 1, "length": 0}, "length must be at least 1"),
    ],
)
def test_bad_read_arguments_are_refused_before_the_file_is_read(hub, workspace, arguments, message):
    reply = hub.call("read_file", path=str(workspace / "missing.docx"), **arguments)
    assert reply.is_error
    assert message in reply.text


def test_sheet_and_range_do_not_apply_to_a_docx(hub, workspace):
    path = put_fixture(workspace, "docx/report.docx")
    reply = hub.call("read_file", path=str(path), sheet="Sheet1")
    assert reply.is_error and f"read_file's sheet parameter does not apply to DOCX files ({path})" in reply.text


# --- read_file: the XML ------------------------------------------------------------------------------------


def test_a_positive_offset_pages_the_pretty_printed_xml_from_line_one(hub, workspace):
    path = put_fixture(workspace, "docx/report.docx")
    reply = hub.call("read_file", path=str(path), offset=1, length=3)
    assert not reply.is_error, reply.text
    head, xml = reply.text.split("\n", 1)
    assert head.startswith(f"[XML of DOCX {path} on device test: lines 1-3 of 395, 392 remaining. Call read_file with offset=4 to continue.")
    assert head.endswith(" Lines 1-355: word/document.xml, document body.]")
    assert xml.split("\n") == [
        xml.split("\n")[0],
        "  <w:body>",
        '    <w:p w14:paraId="1A2B3C00" w14:textId="77777777" w:rsidR="00A1B2C3" w:rsidRDefault="00A1B2C3">',
    ]
    assert xml.startswith("<w:document xmlns:wpc=")


def test_a_page_across_parts_names_each_part_and_its_separator_line(hub, workspace):
    path = put_fixture(workspace, "docx/report.docx")
    reply = hub.call("read_file", path=str(path), offset=354, length=4)
    head, *lines = reply.text.split("\n")
    assert head.endswith(" Lines 1-355: word/document.xml, document body; 357-366: word/header1.xml, header (default).]")
    assert lines == ["  </w:body>", "</w:document>", "<!-- word/header1.xml: header (default) -->", lines[3]]
    assert lines[3].startswith("<w:hdr ")


def test_the_line_the_outline_gives_is_where_the_element_starts(hub, workspace):
    path = put_fixture(workspace, "docx/report.docx")
    reply = hub.call("read_file", path=str(path), offset=52, length=1)
    assert reply.text.split("\n")[1] == "    <w:tbl>"


def test_a_negative_offset_reads_the_last_lines_of_the_xml(hub, workspace):
    path = put_fixture(workspace, "docx/report.docx")
    reply = hub.call("read_file", path=str(path), offset=-2)
    assert reply.text.startswith(f"[XML of DOCX {path} on device test: last 2 lines (394-395 of 395).")
    assert reply.text.endswith("  </w:p>\n</w:ftr>")


def test_an_offset_past_the_end_says_how_long_the_xml_is(hub, workspace):
    path = put_fixture(workspace, "docx/report.docx")
    reply = hub.call("read_file", path=str(path), offset=999)
    assert not reply.is_error
    assert "Offset 999 is past the end of the XML" in reply.text and "which has 395 lines" in reply.text


def test_a_long_xml_page_stops_at_the_budget_with_the_offset_to_continue(make_hub, real_agent, workspace):
    hub = make_hub(real_agent, response_chars=2000)
    path = put_fixture(workspace, "docx/report.docx")
    reply = hub.call("read_file", path=str(path), offset=1, length=1000)
    assert len(reply.text) <= 2000
    found = re.search(r"Stopped at the response limit of 2,000 characters\. Call read_file with offset=(\d+) to continue", reply.text)
    assert found
    shown = reply.text.split("\n")[1:-2]
    nxt = hub.call("read_file", path=str(path), offset=int(found[1]), length=1)
    assert nxt.text.split("\n")[1] not in shown[-1:]


# --- read_multiple_files and URLs ---------------------------------------------------------------------------


def test_read_multiple_files_shows_a_docx_outline_among_text_files(hub, workspace):
    doc = put_fixture(workspace, "docx/report.docx")
    notes = workspace / "notes.txt"
    notes.write_text("plain\n")
    reply = hub.call("read_multiple_files", paths=[str(doc), str(notes)])
    assert not reply.is_error
    assert reply.text.startswith("Read 2 of 2 files.")
    assert "[0] L3 (Title) Quarterly Report" in reply.text
    assert f"--- {notes} ---" in reply.text and "plain" in reply.text


def test_a_broken_docx_in_read_multiple_files_is_reported_inline(hub, workspace):
    doc = workspace / "broken.docx"
    doc.write_bytes(b"not a zip")
    notes = workspace / "notes.txt"
    notes.write_text("plain\n")
    reply = hub.call("read_multiple_files", paths=[str(doc), str(notes)])
    assert reply.text.startswith("Read 1 of 2 files; 1 failed.")
    assert "it is not a readable DOCX file" in reply.text


def test_a_docx_url_is_read_on_the_device_and_outlined(hub):
    routes = {"/r.docx": (200, "application/octet-stream", REPORT), "/doc": (200, MEDIA_TYPE, REPORT)}
    with serve_routes(routes) as base:
        by_name = hub.call("read_file", path=f"{base}/r.docx", isUrl=True)
        by_type = hub.call("read_file", path=f"{base}/doc", isUrl=True, offset=1, length=2)
    assert "[0] L3 (Title) Quarterly Report" in by_name.text
    assert by_type.text.startswith(f"[XML of DOCX {base}/doc on device test: lines 1-2 of 395")


# --- hostile and broken files -------------------------------------------------------------------------------


def bomb_docx() -> bytes:
    """A main part that unpacks to 60 MiB of spaces from about 60 KB: over the 48 MiB read from one part."""
    return make_docx({"word/document.xml": body_xml(" " * (60 << 20))})


def test_a_large_part_that_is_never_read_is_not_taken_for_a_bomb(hub, workspace):
    path = workspace / "media.docx"
    path.write_bytes(make_docx({"word/document.xml": body_xml(para("text")), "word/media/fill.bin": bytes(60 << 20)}))
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error, reply.text
    assert "[0] L3 text" in reply.text


@pytest.mark.parametrize(
    ("make", "message"),
    [
        (lambda: b"plain text, not a document", "it is not a readable DOCX file: it is not a ZIP package"),
        (lambda: REPORT[: len(REPORT) // 2], "damaged or cut short"),
        (lambda: bytes.fromhex("d0cf11e0a1b11ae1") + b"\x00" * 1024, "encrypted with a password"),
        (bomb_docx, "may be a zip bomb"),
        (
            lambda: make_docx({"word/document.xml": '<!DOCTYPE d [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]>' + body_xml(para("&b;"))}),
            "has a DOCTYPE declaration",
        ),
        (lambda: make_docx({"word/document.xml": "<a>" * 300 + "</a>" * 300}), "Excessive depth"),
        (lambda: make_docx({"word/document.xml": body_xml("<w:p>")}), "is not well-formed XML"),
        (lambda: make_docx({"xl/workbook.xml": "<workbook/>"}), "no main document part"),
    ],
    ids=["not-zip", "truncated", "encrypted", "zip-bomb", "entity-bomb", "deep", "malformed", "no-document"],
)
def test_a_hostile_or_broken_docx_is_a_clear_error_and_the_hub_stays_up(hub, workspace, make, message):
    path = workspace / "bad.docx"
    path.write_bytes(make())
    reply = hub.call("read_file", path=str(path))
    assert reply.is_error
    assert reply.text.startswith(f"Cannot read {path} on device test: ")
    assert message in reply.text
    edit = hub.call("edit_block", file_path=str(path), old_string="a", new_string="b")
    assert edit.is_error and message in edit.text
    assert hub.call("list_devices").is_error is False


def test_a_missing_docx_is_reported_by_the_device(hub, workspace):
    reply = hub.call("read_file", path=str(workspace / "nope.docx"))
    assert reply.is_error and "nope.docx" in reply.text


# --- edit_block --------------------------------------------------------------------------------------------


def test_edit_block_replaces_in_the_xml_and_keeps_every_other_part(hub, workspace):
    path = put_fixture(workspace, "docx/report.docx")
    reply = hub.call("edit_block", file_path=str(path), old_string="<w:t>Summary</w:t>", new_string="<w:t>Overview</w:t>")
    assert not reply.is_error, reply.text
    assert reply.text == f"Successfully applied 1 edit to {path}"
    before, after = zip_parts(REPORT), zip_parts(path.read_bytes())
    assert [name for name in before if before[name] != after[name]] == ["word/document.xml"]
    assert "[2] L12 (Heading1) Overview" in hub.call("read_file", path=str(path)).text


def test_a_fragment_copied_from_read_file_matches_in_edit_block(hub, workspace):
    path = put_fixture(workspace, "docx/report.docx")
    page = hub.call("read_file", path=str(path), offset=44, length=8).text.split("\n", 1)[1]
    assert page.startswith("    <w:p ") and "Heading2" in page
    reply = hub.call("edit_block", file_path=str(path), old_string=page, new_string=page.replace("Heading2", "Heading1"))
    assert not reply.is_error, reply.text
    assert "[5] L44 (Heading1) Figures" in hub.call("read_file", path=str(path)).text
    again = hub.call("read_file", path=str(path), offset=44, length=8).text.split("\n", 1)[1]
    assert again == page.replace("Heading2", "Heading1")


def test_edit_block_falls_back_to_headers_and_footers(hub, workspace):
    path = put_fixture(workspace, "docx/report.docx")
    reply = hub.call("edit_block", file_path=str(path), old_string="Company confidential", new_string="Internal only")
    assert not reply.is_error, reply.text
    assert reply.text == f"Successfully applied 1 edit to {path} (in word/header1.xml: old_string is not in the body)"
    before, after = zip_parts(REPORT), zip_parts(path.read_bytes())
    assert [name for name in before if before[name] != after[name]] == ["word/header1.xml"]


def test_a_near_miss_shows_the_character_diff_and_where_to_read(hub, workspace):
    path = put_fixture(workspace, "docx/report.docx")
    old = '        <w:t xml:space="preserve">Revenue grw </w:t>'
    reply = hub.call("edit_block", file_path=str(path), old_string=old, new_string="x")
    assert reply.is_error
    found = re.search(
        r"Exact match not found in (.+), but found similar text with 98% similarity in word/document\.xml, "
        r"starting at line (\d+) of the XML \(read_file offset=\2\)\.",
        reply.text,
    )
    assert found and found[1] == str(path)
    assert '\n        <w:t xml:space="preserve">Revenue gr{+e+}w </w:t>\n' in reply.text
    assert reply.text.endswith('Text in the XML:\n        <w:t xml:space="preserve">Revenue grew </w:t>')
    page = hub.call("read_file", path=str(path), offset=int(found[2]), length=1).text.split("\n")[1]
    assert page == '        <w:t xml:space="preserve">Revenue grew </w:t>'
    assert path.read_bytes() == REPORT


def test_a_distant_near_miss_compares_whole_lines_as_for_text_files(hub, workspace):
    path = put_fixture(workspace, "docx/report.docx")
    reply = hub.call("edit_block", file_path=str(path), old_string="<w:t>Revenue grew </w:t>", new_string="x")
    assert reply.is_error
    assert f"Search content not found in {path}. The closest text, in word/document.xml, starting at line" in reply.text
    assert "is only 45% similar, below the 70% threshold" in reply.text
    assert '{-<w:t-}{+        <w:t xml:space="preserve"+}>Revenue grew </w:t>' in reply.text
    assert path.read_bytes() == REPORT


def test_a_count_mismatch_changes_nothing(hub, workspace):
    path = put_fixture(workspace, "docx/report.docx")
    reply = hub.call("edit_block", file_path=str(path), old_string="<w:tc>", new_string="<w:tc>")
    assert reply.is_error
    assert f"Expected 1 occurrence of old_string but found 6 in {path}; nothing was changed." in reply.text
    assert path.read_bytes() == REPORT
    ok = hub.call("edit_block", file_path=str(path), old_string="<w:tc>", new_string="<w:tc>", expected_replacements=6)
    assert ok.text == f"Successfully applied 6 edits to {path}"


def test_an_edit_that_would_break_the_xml_writes_nothing(hub, workspace):
    path = put_fixture(workspace, "docx/report.docx")
    reply = hub.call("edit_block", file_path=str(path), old_string="<w:t>Summary</w:t>", new_string="<w:t>Summary</w:p>")
    assert reply.is_error
    assert f"Cannot edit {path} on device test: after this edit word/document.xml would not be well-formed XML" in reply.text
    assert path.read_bytes() == REPORT


def test_nothing_found_anywhere_says_so(hub, workspace):
    path = workspace / "tiny.docx"
    path.write_bytes(make_docx({"word/document.xml": body_xml(para("abc"))}))
    reply = hub.call("edit_block", file_path=str(path), old_string="zzzzzzzzzzzzzzzzzz" * 20, new_string="y")
    assert reply.is_error
    assert "only" in reply.text and "% similar" in reply.text


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"new_string": "x"}, "edit_block on a DOCX file needs old_string and new_string"),
        ({"old_string": "", "new_string": "x"}, "old_string must not be empty"),
        ({"old_string": "a", "new_string": "b", "expected_replacements": 0}, "expected_replacements must be at least 1"),
        ({"old_string": "a", "new_string": "b", "options": {"x": 1}}, "edit_block's options parameter does not apply to DOCX files"),
    ],
)
def test_bad_edit_arguments_are_refused_before_the_file_is_read(hub, workspace, arguments, message):
    reply = hub.call("edit_block", file_path=str(workspace / "missing.docx"), **arguments)
    assert reply.is_error and message in reply.text


def test_a_change_made_while_editing_is_not_overwritten(hub, workspace, monkeypatch):
    from ubique_hub.documents import docx

    path = put_fixture(workspace, "docx/report.docx")
    real = docx.run_job

    async def meanwhile(converter, inputs, params, budget):
        path.write_bytes(b"another program wrote this")
        return await real(converter, inputs, params, budget)

    monkeypatch.setattr(docx, "run_job", meanwhile)
    reply = hub.call("edit_block", file_path=str(path), old_string="<w:t>Summary</w:t>", new_string="<w:t>Overview</w:t>")
    assert reply.is_error and "changed after the hub read it, so the hub did not overwrite it" in reply.text
    assert path.read_bytes() == b"another program wrote this"


# --- write_file --------------------------------------------------------------------------------------------


def test_write_file_creates_a_docx_from_markdown_headings_and_lines(hub, workspace):
    path = workspace / "new.docx"
    reply = hub.call("write_file", path=str(path), content="# Plan\n\nFirst line.\n## Steps\nDo it.\n")
    assert not reply.is_error, reply.text
    assert reply.text == f"Successfully wrote {path} as a new DOCX (4 paragraphs, 2 of them headings)"
    parts = zip_parts(path.read_bytes())
    assert b"<Application>Ubique</Application>" in parts["docProps/app.xml"]
    outline = hub.call("read_file", path=str(path)).text
    assert "\n\n[0] L3 (Heading1) Plan\n[1] L11 First line.\n[2] L16 (Heading2) Steps\n[3] L24 Do it.\n\n" in outline


def test_chunked_writes_rewrite_then_append(hub, workspace):
    path = workspace / "chunks.docx"
    hub.call("write_file", path=str(path), content="# One\nalpha")
    second = hub.call("write_file", path=str(path), content="## Two\nbeta", mode="append")
    assert second.text == f"Successfully appended 2 paragraphs (1 heading) to {path}; its body now has 4 paragraphs"
    hub.call("write_file", path=str(path), content="gamma", mode="append")
    outline = hub.call("read_file", path=str(path)).text
    assert [line.split(" ", 2)[2] for line in outline.split("\n") if line.startswith("[") and " L" in line[:8]] == [
        "(Heading1) One",
        "alpha",
        "(Heading2) Two",
        "beta",
        "gamma",
    ]


def test_rewriting_a_docx_ubique_wrote_replaces_it(hub, workspace):
    path = workspace / "mine.docx"
    hub.call("write_file", path=str(path), content="# Old")
    reply = hub.call("write_file", path=str(path), content="# New")
    assert reply.text == f"Successfully rewrote {path}, a DOCX Ubique wrote earlier (1 paragraph, 1 of them a heading)"
    assert "(Heading1) New" in hub.call("read_file", path=str(path)).text


def test_rewriting_a_docx_made_elsewhere_is_refused(hub, workspace):
    path = put_fixture(workspace, "docx/report.docx")
    reply = hub.call("write_file", path=str(path), content="# Replace")
    assert reply.is_error
    assert f"write_file did not replace {path} on device test: it is a DOCX made by Hand-assembled test fixture" in reply.text
    assert "use edit_block" in reply.text and "mode='append'" in reply.text and "move_file" in reply.text
    assert path.read_bytes() == REPORT


def test_appending_to_a_docx_made_elsewhere_keeps_its_other_parts(hub, workspace):
    path = put_fixture(workspace, "docx/report.docx")
    reply = hub.call("write_file", path=str(path), content="## Added\nMore text.", mode="append")
    assert not reply.is_error, reply.text
    before, after = zip_parts(REPORT), zip_parts(path.read_bytes())
    assert [name for name in before if before[name] != after[name]] == ["word/document.xml"]
    assert "(Heading2) Added" in hub.call("read_file", path=str(path)).text


@pytest.mark.parametrize("mode", ["rewrite", "append"])
def test_a_file_that_is_not_a_docx_is_left_alone(hub, workspace, mode):
    path = workspace / "fake.docx"
    path.write_bytes(b"original")
    reply = hub.call("write_file", path=str(path), content="# x", mode=mode)
    assert reply.is_error
    assert f"{path} on device test already exists and write_file cannot use it: it is not a readable DOCX file" in reply.text
    assert path.read_bytes() == b"original"


@pytest.mark.parametrize("mode", ["rewrite", "append"])
def test_a_file_made_while_a_new_docx_is_built_is_not_replaced(hub, workspace, monkeypatch, mode):
    from ubique_hub.documents import docx

    path = workspace / "new.docx"
    real = docx.run_job

    async def meanwhile(converter, inputs, params, budget):
        result = await real(converter, inputs, params, budget)
        path.write_bytes(b"another program made this")
        return result

    monkeypatch.setattr(docx, "run_job", meanwhile)
    reply = hub.call("write_file", path=str(path), content="# New", mode=mode)
    assert reply.is_error and f"{path} on device test already exists, so the hub did not overwrite it" in reply.text
    assert path.read_bytes() == b"another program made this"


def test_content_a_docx_cannot_hold_is_refused(hub, workspace):
    path = workspace / "bad.docx"
    reply = hub.call("write_file", path=str(path), content="ok\nbad\x01char")
    assert reply.is_error
    assert "content has a character a DOCX cannot hold (U+0001) on line 2" in reply.text
    assert not path.exists()


def test_appending_nothing_leaves_the_file(hub, workspace):
    path = put_fixture(workspace, "docx/report.docx")
    reply = hub.call("write_file", path=str(path), content="\n\n", mode="append")
    assert reply.text == f"Nothing appended to {path}: content has no lines with text."
    assert path.read_bytes() == REPORT


# --- size ----------------------------------------------------------------------------------------------------


def test_a_large_document_reads_and_edits_within_the_call(hub, workspace):
    path = workspace / "large.docx"
    body = "".join(para(f"Paragraph {i} with some ordinary words in it to make it longer.") for i in range(6000))
    path.write_bytes(make_docx({"word/document.xml": body_xml(body)}))
    outline = hub.call("read_file", path=str(path))
    assert not outline.is_error and "Call read_file with offset=0 and options=" in outline.text
    tail = hub.call("read_file", path=str(path), offset=-3)
    assert tail.text.endswith("  </w:body>\n</w:document>")
    edit = hub.call("edit_block", file_path=str(path), old_string="<w:t>Paragraph 5999 with", new_string="<w:t>Last paragraph with")
    assert not edit.is_error, edit.text
    typo = "        <w:t>Paragraph 3000 wiht some ordinary words in it to make it longer.</w:t>"
    near = hub.call("edit_block", file_path=str(path), old_string=typo, new_string="x")
    assert "found similar text with 98% similarity in word/document.xml" in near.text
