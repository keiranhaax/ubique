"""The DOCX XML layer, in-process (it runs inside the sandbox worker): safe parsing, the pretty-printed view
edit_block works on, its inverse, and line numbers. The view must be stable (the same bytes always give
the same text, and writing an unchanged view back gives the same view) and must never change the text
of the document: whitespace inside a text run is content.
"""

import pytest
from lxml import etree

from ubique_hub.documents.docx_xml import child_lines, compact, parse, pretty, to_bytes
from ubique_hub.documents.types import ConversionError

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS = f'xmlns:w="{W}"'
NBSP = "\N{NO-BREAK SPACE}"


def doc(body: str, extra: str = "") -> bytes:
    head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n'
    return f"{head}<w:document {NS}{extra}><w:body>{body}</w:body></w:document>".encode()


PARAGRAPH = '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t xml:space="preserve">  Two  spaces </w:t></w:r></w:p>'


# --- parsing ---------------------------------------------------------------------------------------------


def test_a_doctype_is_refused_before_anything_is_expanded():
    bomb = (
        b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
        b'<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
        b'<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">]>'
        b"<w:document " + NS.encode() + b"><w:body><w:p><w:r><w:t>&lol3;</w:t></w:r></w:p></w:body></w:document>"
    )
    with pytest.raises(ConversionError, match=r"word/document.xml has a DOCTYPE declaration.*entity bomb"):
        parse("word/document.xml", bomb)


def test_an_external_entity_is_refused():
    xxe = b'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]><d>&x;</d>'
    with pytest.raises(ConversionError, match="DOCTYPE"):
        parse("word/document.xml", xxe)


def test_malformed_xml_names_the_part_and_the_problem():
    with pytest.raises(ConversionError, match=r"word/header1.xml is not well-formed XML \(.*line 1"):
        parse("word/header1.xml", b"<w:hdr " + NS.encode() + b"><w:p></w:hdr>")


def test_absurd_nesting_is_a_clear_error():
    deep = b"<a>" * 300 + b"x" + b"</a>" * 300
    with pytest.raises(ConversionError, match="not well-formed XML.*depth"):
        parse("word/document.xml", deep)


def test_a_huge_text_node_is_a_clear_error():
    big = b"<a>" + b"x" * 10_000_001 + b"</a>"
    with pytest.raises(ConversionError, match="not well-formed XML.*too long"):
        parse("word/document.xml", big)


# --- the pretty-printed view ----------------------------------------------------------------------------


def test_the_view_puts_each_element_on_its_own_line_and_keeps_text_runs_whole():
    text = pretty(parse("word/document.xml", doc(PARAGRAPH)))
    assert text == (
        f"<w:document {NS}>\n"
        "  <w:body>\n"
        "    <w:p>\n"
        "      <w:pPr>\n"
        '        <w:pStyle w:val="Heading1"/>\n'
        "      </w:pPr>\n"
        "      <w:r>\n"
        '        <w:t xml:space="preserve">  Two  spaces </w:t>\n'
        "      </w:r>\n"
        "    </w:p>\n"
        "  </w:body>\n"
        "</w:document>"
    )


def test_the_view_replaces_whitespace_between_elements_with_its_own_indentation():
    spaced = doc("\n\t<w:p>\n   <w:r> <w:t>a</w:t>\r\n</w:r></w:p>  ")
    plain = doc("<w:p><w:r><w:t>a</w:t></w:r></w:p>")
    assert pretty(parse("word/document.xml", spaced)) == pretty(parse("word/document.xml", plain))


def test_whitespace_only_text_in_a_run_is_content_and_stays():
    text = pretty(parse("d", doc('<w:p><w:r><w:t xml:space="preserve"> </w:t></w:r><w:r><w:t>\n</w:t></w:r></w:p>')))
    assert '<w:t xml:space="preserve"> </w:t>' in text
    assert "<w:t>\n</w:t>" in text


def test_a_no_break_space_is_not_layout_whitespace():
    root = parse("d", doc(f"<w:p>{NBSP}<w:r><w:t>a</w:t></w:r></w:p>"))
    assert f"<w:p>{NBSP}<w:r><w:t>a</w:t></w:r></w:p>" in pretty(root)


def test_mixed_content_is_shown_exactly_as_it_is():
    root = parse("d", doc("<w:p>loose text<w:r><w:t>a</w:t></w:r>\n more</w:p>"))
    assert "    <w:p>loose text<w:r><w:t>a</w:t></w:r>\n more</w:p>\n" in pretty(root)


def test_an_element_under_xml_space_preserve_keeps_its_whitespace():
    root = parse("d", doc('<w:p xml:space="preserve"> <w:r><w:t>a</w:t></w:r> </w:p>'))
    assert '<w:p xml:space="preserve"> <w:r><w:t>a</w:t></w:r> </w:p>' in pretty(root)


def test_comments_and_processing_instructions_get_their_own_lines():
    root = parse("d", doc("<!-- note --><w:p/><?app hint?>"))
    assert "    <!-- note -->\n    <w:p/>\n    <?app hint?>\n" in pretty(root)


def test_namespaces_declared_inside_the_body_stay_where_they_are():
    inner = '<w:p><w:r><mc:AlternateContent xmlns:mc="urn:mc"><mc:Choice Requires="x"/></mc:AlternateContent></w:r></w:p>'
    text = pretty(parse("d", doc(inner)))
    assert '<mc:AlternateContent xmlns:mc="urn:mc">' in text
    assert text.count("xmlns:mc") == 1


# --- back to bytes -------------------------------------------------------------------------------------


def test_an_unchanged_view_writes_back_to_the_same_view():
    original = parse("word/document.xml", doc(PARAGRAPH + "<w:tbl><w:tr><w:tc><w:p/></w:tc></w:tr></w:tbl>"))
    view = pretty(original)
    written = compact("word/document.xml", view)
    assert pretty(parse("word/document.xml", written)) == view


def test_writing_back_removes_the_layout_and_keeps_the_text():
    view = pretty(parse("word/document.xml", doc(PARAGRAPH)))
    written = compact("word/document.xml", view, standalone=True)
    assert written.startswith(b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n<w:document')
    assert b"\n " not in written.split(b"\r\n", 1)[1]
    assert b'<w:t xml:space="preserve">  Two  spaces </w:t>' in written


def test_writing_back_text_that_is_not_xml_is_refused():
    with pytest.raises(ConversionError, match="word/document.xml would not be well-formed XML"):
        compact("word/document.xml", "<w:document " + NS + "><w:body><w:p></w:body></w:document>")


def test_writing_back_refuses_a_doctype():
    with pytest.raises(ConversionError, match="DOCTYPE"):
        compact("word/document.xml", '<!DOCTYPE x [<!ENTITY a "b">]><w:document ' + NS + "/>")


def test_writing_back_keeps_an_undeclared_prefix_out():
    with pytest.raises(ConversionError, match="not be well-formed XML.*prefix"):
        compact("word/document.xml", "<w:document " + NS + "><w:body><x:p/></w:body></w:document>")


def test_to_bytes_writes_the_declaration_word_writes():
    root = etree.fromstring(b"<a><b/></a>")
    assert to_bytes(root, True) == b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n<a><b/></a>'
    assert to_bytes(root, None) == b'<?xml version="1.0" encoding="UTF-8"?>\r\n<a><b/></a>'
    assert to_bytes(root, False).startswith(b'<?xml version="1.0" encoding="UTF-8" standalone="no"?>')


# --- line numbers --------------------------------------------------------------------------------------


def test_child_lines_are_where_each_child_starts_in_the_view():
    body = PARAGRAPH + '<w:p><w:r><w:t xml:space="preserve">multi\nline</w:t></w:r></w:p><!-- c\nd --><w:sectPr/>'
    root = parse("d", doc(body))
    lines = pretty(root).split("\n")
    body_line = child_lines(root, 1)[0]
    assert lines[body_line - 1] == "  <w:body>"
    starts = child_lines(root[0], body_line)
    assert [lines[n - 1].strip()[:8] for n in starts] == ["<w:p>", "<w:p>", "<!-- c", "<w:sectP"]


def test_child_lines_can_stop_early():
    root = parse("d", doc("<w:p/><w:p/><w:p/>"))
    pretty(root)
    assert child_lines(root[0], 2) == [3, 4, 5]
    assert child_lines(root[0], 2, count=2) == [3, 4]
