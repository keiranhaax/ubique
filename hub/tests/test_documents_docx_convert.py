"""The DOCX edit and write converters, in-process (worker side). The MCP tests in test_documents_docx.py
run the same functions in the sandbox; these check the packages they produce part by part.
"""

import io
import zipfile

import pytest
from lxml import etree

from conftest import fixture_bytes
from ubique_hub.documents import docx_convert
from ubique_hub.documents.docx_markdown import bad_character, paragraphs
from ubique_hub.documents.types import ConversionError

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
REPORT = fixture_bytes("docx/report.docx")
CREATED = "2026-12-04T03:00:00Z"
LIMIT = 16 << 20


def parts(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert z.testzip() is None
        return {name: z.read(name) for name in z.namelist()}


def edit(old: str, new: str, expected: int = 1, data: bytes = REPORT, max_bytes: int = LIMIT):
    params = {"old": old, "new": new, "expected": expected, "max_bytes": max_bytes}
    return docx_convert.edit({"docx": data}, params)


def write(content: str, mode: str = "rewrite", existing: bytes | None = None):
    inputs = {} if existing is None else {"docx": existing}
    return docx_convert.write(inputs, {"content": content, "mode": mode, "created": CREATED, "max_bytes": LIMIT})


def outline_texts(data: bytes) -> list[str]:
    result = docx_convert.outline({"docx": data}, {"start": 0, "max_chars": 100_000}).data
    return [text.split(" ", 2)[2] for _, text in result["entries"]] + result["headers"]


def package(parts_: dict[str, str]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in parts_.items():
            z.writestr(name, text)
    return out.getvalue()


def rels(*entries: tuple[str, str, str]) -> str:
    items = "".join(f'<Relationship Id="{i}" Type="{REL}/{kind}" Target="{target}"/>' for i, kind, target in entries)
    return f'<Relationships xmlns="{PKG}">{items}</Relationships>'


def styles(*defined: tuple[str, str]) -> str:
    items = "".join(f'<w:style w:type="paragraph" w:styleId="{sid}"><w:name w:val="{name}"/></w:style>' for sid, name in defined)
    return f'<w:styles xmlns:w="{W}">{items}</w:styles>'


def document(body: str) -> str:
    return f'<w:document xmlns:w="{W}" xmlns:r="{REL}"><w:body>{body}</w:body></w:document>'


# --- edit: the body ------------------------------------------------------------------------------------------


def test_an_edit_in_the_body_changes_only_the_document_part():
    result = edit("<w:t>Summary</w:t>", "<w:t>Overview</w:t>")
    assert result.data == {"status": "edited", "replacements": 1, "where": "body", "parts": ["word/document.xml"]}
    before, after = parts(REPORT), parts(result.files["docx"])
    assert list(after) == list(before)
    assert [name for name in before if before[name] != after[name]] == ["word/document.xml"]
    assert "(Heading1) Overview" in outline_texts(result.files["docx"])
    assert after["word/document.xml"].startswith(b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n<w:document ')
    assert b"\n " not in after["word/document.xml"][60:]


def test_text_and_whitespace_outside_the_edit_are_unchanged():
    result = edit("<w:t>Summary</w:t>", "<w:t>Overview</w:t>")
    texts_before = [t.text for t in etree.fromstring(parts(REPORT)["word/document.xml"]).iter(f"{{{W}}}t")]
    texts_after = [t.text for t in etree.fromstring(parts(result.files["docx"])["word/document.xml"]).iter(f"{{{W}}}t")]
    assert texts_after == [("Overview" if t == "Summary" else t) for t in texts_before]
    assert "Revenue grew " in texts_after and " in the third " in texts_after


def test_a_multi_line_fragment_from_the_view_matches():
    old = '      <w:pPr>\n        <w:pStyle w:val="Heading2"/>\n      </w:pPr>'
    new = '      <w:pPr>\n        <w:pStyle w:val="Heading1"/>\n      </w:pPr>'
    result = edit(old, new)
    assert result.data["replacements"] == 1
    assert "(Heading1) Figures" in outline_texts(result.files["docx"])


def test_expected_replacements_must_match_the_count():
    result = edit("<w:r>", "<w:r>")
    assert result.data["status"] == "count_mismatch" and result.data["where"] == "body"
    assert result.data["found"] > 10 and result.files == {}


def test_several_replacements_when_expected():
    result = edit("<w:t>950</w:t>", "<w:t>975</w:t>", expected=1)
    assert result.data["replacements"] == 1
    many = edit("w:rsidR=", "w:rsidR=", expected=edit("w:rsidR=", "x").data["found"])
    assert many.data["status"] == "edited"


def test_an_edit_that_breaks_the_xml_writes_nothing():
    with pytest.raises(ConversionError, match="after this edit word/document.xml would not be well-formed XML"):
        edit("<w:t>Summary</w:t>", "<w:t>Overview</w:p>")


def test_an_edit_that_replaces_the_root_or_removes_the_body_writes_nothing():
    small = package({"word/document.xml": document("<w:p/>")})
    with pytest.raises(ConversionError, match="<w:other> as its root element instead of <w:document>"):
        edit("w:document", "w:other", expected=2, data=small)
    with pytest.raises(ConversionError, match="no <w:body>"):
        edit("  <w:body>\n    <w:p/>\n  </w:body>", "  <w:other/>", data=small)


def test_a_result_over_the_size_limit_writes_nothing():
    with pytest.raises(ConversionError, match="more than the 1,000"):
        edit("<w:t>Summary</w:t>", "<w:t>Overview</w:t>", max_bytes=1000)


# --- edit: headers and footers -------------------------------------------------------------------------------


def test_text_only_in_a_header_is_edited_there():
    result = edit("<w:t>Company confidential</w:t>", "<w:t>Internal</w:t>")
    assert result.data == {"status": "edited", "replacements": 1, "where": "headers", "parts": ["word/header1.xml"]}
    before, after = parts(REPORT), parts(result.files["docx"])
    assert [name for name in before if before[name] != after[name]] == ["word/header1.xml"]
    assert any(line.endswith("word/header1.xml: Internal") for line in outline_texts(result.files["docx"]))


def test_the_body_wins_over_headers():
    data = package(
        {
            "word/document.xml": document('<w:p><w:r><w:t>Draft</w:t></w:r></w:p><w:sectPr><w:headerReference w:type="default" r:id="h"/></w:sectPr>'),
            "word/_rels/document.xml.rels": rels(("h", "header", "header1.xml")),
            "word/header1.xml": f'<w:hdr xmlns:w="{W}"><w:p><w:r><w:t>Draft</w:t></w:r></w:p></w:hdr>',
        }
    )
    result = edit("<w:t>Draft</w:t>", "<w:t>Final</w:t>", data=data)
    assert result.data["parts"] == ["word/document.xml"]
    assert parts(result.files["docx"])["word/header1.xml"] == parts(data)["word/header1.xml"]


def test_matches_across_headers_and_footers_are_counted_together():
    data = package(
        {
            "word/document.xml": document("<w:p/>"),
            "word/_rels/document.xml.rels": rels(("h", "header", "header1.xml"), ("f", "footer", "footer1.xml")),
            "word/header1.xml": f'<w:hdr xmlns:w="{W}"><w:p><w:r><w:t>Draft</w:t></w:r></w:p></w:hdr>',
            "word/footer1.xml": f'<w:ftr xmlns:w="{W}"><w:p><w:r><w:t>Draft</w:t></w:r></w:p></w:ftr>',
        }
    )
    mismatch = edit("<w:t>Draft</w:t>", "<w:t>Final</w:t>", data=data)
    assert mismatch.data == {"status": "count_mismatch", "found": 2, "where": "headers"}
    both = edit("<w:t>Draft</w:t>", "<w:t>Final</w:t>", expected=2, data=data)
    assert both.data == {"status": "edited", "replacements": 2, "where": "headers", "parts": ["word/header1.xml", "word/footer1.xml"]}


# --- edit: no match -------------------------------------------------------------------------------------------


def test_a_near_miss_in_the_body_gives_its_line_in_the_view():
    result = edit("<w:t>Sumary</w:t>", "<w:t>Overview</w:t>")
    near = result.data["near"]
    assert result.data["status"] == "no_match" and result.files == {}
    assert near["part"] == "word/document.xml"
    assert near["found"] == "        <w:t>Summary</w:t>"
    assert near["diff"] == "{-<w:t>Su-}{+        <w:t>Sum+}mary</w:t>"
    view = docx_convert.xml_page({"docx": REPORT}, {"offset": near["line"], "length": 1, "max_chars": 1000}).data
    assert view["lines"] == ["        <w:t>Summary</w:t>"]


def test_a_near_miss_in_a_footer_gives_its_line_in_the_stream():
    near = edit("<w:t>2</w:t>", "<w:t>3</w:t>").data["near"]
    assert near["part"] == "word/footer1.xml"
    view = docx_convert.xml_page({"docx": REPORT}, {"offset": near["line"], "length": 1, "max_chars": 1000}).data
    assert view["lines"] == [near["found"]]


# --- write: new documents ------------------------------------------------------------------------------------

CONTENT = "# Report\n\nIntro line with  two spaces.\n## Part one\nName:\tValue\n### Detail ###\n#### not a heading\n#no space\n"


def test_markdown_headings_become_heading_paragraphs():
    assert paragraphs(CONTENT) == [
        (1, "Report"),
        (0, "Intro line with  two spaces."),
        (2, "Part one"),
        (0, "Name:\tValue"),
        (3, "Detail"),
        (0, "#### not a heading"),
        (0, "#no space"),
    ]
    assert paragraphs("\r\n  # Spaced\r\n\r\n") == [(1, "Spaced")]
    assert paragraphs("") == []


def test_characters_xml_cannot_hold_are_found():
    assert bad_character("fine\ttext\n") is None
    assert bad_character("a\nb\x00c") == (0, 2)
    assert bad_character("\x0b") == (0x0B, 1)


def test_a_new_document_reads_back_with_its_headings_and_text():
    result = write(CONTENT)
    assert result.data == {"status": "created", "paragraphs": 7, "headings": 3, "total": 7, "application": "Ubique", "styles_missing": False}
    assert outline_texts(result.files["docx"]) == [
        "(Heading1) Report",
        "Intro line with  two spaces.",
        "(Heading2) Part one",
        "Name:\tValue",
        "(Heading3) Detail",
        "#### not a heading",
        "#no space",
    ]


def test_a_new_document_is_a_complete_package():
    found = parts(write(CONTENT).files["docx"])
    assert list(found) == [
        "[Content_Types].xml",
        "_rels/.rels",
        "word/document.xml",
        "word/_rels/document.xml.rels",
        "word/styles.xml",
        "docProps/core.xml",
        "docProps/app.xml",
    ]
    types = etree.fromstring(found["[Content_Types].xml"])
    overrides = {o.get("PartName"): o.get("ContentType") for o in types if o.get("PartName")}
    defaults = {o.get("Extension"): o.get("ContentType") for o in types if o.get("Extension")}
    assert defaults == {"rels": "application/vnd.openxmlformats-package.relationships+xml", "xml": "application/xml"}
    ct = "application/vnd.openxmlformats-officedocument"
    assert overrides == {
        "/word/document.xml": f"{ct}.wordprocessingml.document.main+xml",
        "/word/styles.xml": f"{ct}.wordprocessingml.styles+xml",
        "/docProps/core.xml": "application/vnd.openxmlformats-package.core-properties+xml",
        "/docProps/app.xml": f"{ct}.extended-properties+xml",
    }
    for name, data in found.items():
        etree.fromstring(data)
        assert data.startswith(b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n')
    targets = [r.get("Target") for r in etree.fromstring(found["_rels/.rels"])]
    assert targets == ["word/document.xml", "docProps/core.xml", "docProps/app.xml"]
    assert [r.get("Target") for r in etree.fromstring(found["word/_rels/document.xml.rels"])] == ["styles.xml"]
    assert b"<Application>Ubique</Application>" in found["docProps/app.xml"]
    assert b'<dcterms:created xsi:type="dcterms:W3CDTF">2026-12-04T03:00:00Z</dcterms:created>' in found["docProps/core.xml"]


def test_heading_styles_are_defined_with_outline_levels():
    found = parts(write(CONTENT).files["docx"])
    root = etree.fromstring(found["word/styles.xml"])
    by_id = {s.get(f"{{{W}}}styleId"): s for s in root.iter(f"{{{W}}}style")}
    assert {"Normal", "Heading1", "Heading2", "Heading3"} <= set(by_id)
    level = by_id["Heading2"].find(f".//{{{W}}}outlineLvl").get(f"{{{W}}}val")
    assert level == "1"
    assert by_id["Heading1"].find(f"{{{W}}}name").get(f"{{{W}}}val") == "heading 1"


def test_spaces_are_kept_and_tabs_become_tab_elements():
    xml = parts(write("  lead and trail  \na\tb").files["docx"])["word/document.xml"].decode()
    assert '<w:t xml:space="preserve">  lead and trail  </w:t>' in xml
    assert "<w:t>a</w:t><w:tab/><w:t>b</w:t>" in xml
    assert xml.count("xmlns:w=") == 1


def test_rewriting_a_document_ubique_wrote_replaces_it():
    first = write("# Old").files["docx"]
    result = write("# New", existing=first)
    assert result.data["status"] == "replaced"
    assert outline_texts(result.files["docx"]) == ["(Heading1) New"]


def test_rewriting_a_document_made_elsewhere_is_refused_without_a_file():
    result = write("# New", existing=REPORT)
    assert result.data["status"] == "foreign"
    assert result.data["application"] == "Hand-assembled test fixture"
    assert result.files == {}


def test_a_document_whose_properties_name_no_program_is_foreign():
    bare = package({"word/document.xml": document("<w:p/>")})
    assert write("# New", existing=bare).data["application"] == ""
    props = '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"><Pages>1</Pages></Properties>'
    unnamed = package(
        {
            "word/document.xml": document("<w:p/>"),
            "_rels/.rels": f'<Relationships xmlns="{PKG}"><Relationship Id="a" Type="{REL}/extended-properties" Target="docProps/app.xml"/></Relationships>',
            "docProps/app.xml": props,
        }
    )
    result = write("# New", existing=unnamed)
    assert result.data["status"] == "foreign" and result.data["application"] == ""


def test_rewriting_something_that_is_not_a_docx_is_an_error():
    with pytest.raises(ConversionError, match="not a ZIP package"):
        write("# New", existing=b"original")


# --- write: append -------------------------------------------------------------------------------------------


def test_appending_adds_paragraphs_before_the_section_properties_and_keeps_every_other_part():
    result = write("## Next steps\nShip it.", mode="append", existing=REPORT)
    assert result.data["status"] == "appended" and result.data["paragraphs"] == 2 and result.data["total"] == 14
    before, after = parts(REPORT), parts(result.files["docx"])
    assert [name for name in before if before[name] != after[name]] == ["word/document.xml"]
    texts = outline_texts(result.files["docx"])
    assert texts[texts.index("content control: Signed: ________") + 1 :][:2] == ["(Heading2) Next steps", "Ship it."]
    body = etree.fromstring(after["word/document.xml"]).find(f"{{{W}}}body")
    assert body[-1].tag == f"{{{W}}}sectPr"


def test_appending_uses_the_documents_own_heading_style_ids():
    data = package(
        {
            "word/document.xml": document("<w:p/>"),
            "word/_rels/document.xml.rels": rels(("s", "styles", "styles.xml")),
            "word/styles.xml": styles(("berschrift1", "heading 1"), ("Normal", "Normal")),
        }
    )
    result = write("# Titel", mode="append", existing=data)
    assert outline_texts(result.files["docx"]) == ["(berschrift1) Titel"]
    assert parts(result.files["docx"])["word/styles.xml"] == parts(data)["word/styles.xml"]


def test_appending_a_heading_level_the_document_lacks_adds_its_style():
    data = package(
        {
            "word/document.xml": document("<w:p/>"),
            "word/_rels/document.xml.rels": rels(("s", "styles", "styles.xml")),
            "word/styles.xml": styles(("Heading1", "heading 1")),
        }
    )
    result = write("## Sub", mode="append", existing=data)
    root = etree.fromstring(parts(result.files["docx"])["word/styles.xml"])
    names = [s.find(f"{{{W}}}name").get(f"{{{W}}}val") for s in root.iter(f"{{{W}}}style")]
    assert names == ["heading 1", "heading 2"]
    assert outline_texts(result.files["docx"]) == ["(Heading2) Sub"]


def test_appending_to_a_document_without_styles_says_so():
    data = package({"word/document.xml": document("<w:p/>")})
    result = write("# Title", mode="append", existing=data)
    assert result.data["styles_missing"] is True
    assert outline_texts(result.files["docx"]) == ["(Heading1) Title"]


def test_appending_nothing_writes_nothing():
    result = write("\n\n", mode="append", existing=REPORT)
    assert result.data["paragraphs"] == 0 and result.files == {}


def test_a_new_document_over_the_size_limit_is_an_error():
    params = {"content": "x", "mode": "rewrite", "created": CREATED, "max_bytes": 500}
    with pytest.raises(ConversionError, match="the new document would be [0-9,]+ bytes, more than the 500 the hub writes back"):
        docx_convert.write({}, params)


def test_appending_to_a_new_path_creates_the_document():
    result = write("text", mode="append")
    assert result.data["status"] == "created"
