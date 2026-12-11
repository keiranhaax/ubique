"""write_pdf's pure parts and its converters run in-process: the argument rules (pdf_write_args), where an
image source points (pdf_write_assets), the checks on a converter's result and the reply
(pdf_write_reply), and the worker-side code (pdf_write_convert, pdf_write_convert_pages), which the
sandbox runs in a subprocess where coverage cannot see it. The test process may import the libraries; the
hub process may not (test_dependencies).
"""

import base64
import io
import random
import time
import xml.etree.ElementTree as ElementTree

import markdown
import pypdf
import pytest
import tinyhtml5

from conftest import fixture_bytes, png_bytes
from ubique_hub.documents import pdf_write_args as args
from ubique_hub.documents import pdf_write_assets as assets
from ubique_hub.documents import pdf_write_convert as convert
from ubique_hub.documents import pdf_write_convert_pages as pages
from ubique_hub.documents import pdf_write_reply as reply
from ubique_hub.documents.types import ConversionError, Converted, SandboxError
from ubique_hub.errors import AgentInternalError, NotFound, PermissionDenied, PolicyDenied, ToolInputError
from ubique_hub.files_common import FileToolError

MARGINS = [56.693] * 4
PAGE = {"size": None, "landscape": None, "margin": MARGINS}
FOUR = fixture_bytes("pdf_write/four-pages.pdf")
TWO = fixture_bytes("pdf_write/two-pages-a5.pdf")
CARD = fixture_bytes("images/testcard.png")


def texts(pdf: bytes) -> list[str]:
    return [page.extract_text().strip() for page in pypdf.PdfReader(io.BytesIO(pdf)).pages]


# --- pdf_write_args: modes and names -----------------------------------------------------------------


def test_create_writes_to_path_when_output_path_is_omitted():
    request = args.parse({"path": "/w/a.pdf", "content": "# x"})
    assert request == args.Create("/w/a.pdf", False, None, "# x", args.PageOptions())


def test_create_writes_to_output_path_and_remembers_the_unused_path():
    request = args.parse({"path": "/w/draft.pdf", "outputPath": "/w/final.PDF", "content": "# x"})
    assert (request.target, request.replace, request.unused_path) == ("/w/final.PDF", False, "/w/draft.pdf")


@pytest.mark.parametrize("output", ["/w/a.pdf", "/w/./a.pdf", "/w//a.pdf"])
def test_naming_the_target_as_path_and_output_path_asks_to_replace_it(output):
    request = args.parse({"path": "/w/a.pdf", "outputPath": output, "content": "# x"})
    assert (request.replace, request.unused_path) == (True, None)


@pytest.mark.parametrize(("arguments", "which"), [
    ({"path": "/w/notes.md"}, "path"),
    ({"path": "/w/a.pdf", "outputPath": "/w/out"}, "outputPath"),
    ({"path": "/w/a.pdf", "outputPath": "/w/.pdf"}, "outputPath"),
])
def test_the_target_must_end_in_pdf(arguments, which):
    with pytest.raises(ToolInputError, match=f"so {which} must end in .pdf"):
        args.parse(arguments | {"content": "# x"})


def test_markdown_beyond_the_limit_is_refused():
    with pytest.raises(ToolInputError, match="content has 2,000,001 characters"):
        args.parse({"path": "/w/a.pdf", "content": "x" * 2_000_001})


def test_modify_parses_operations_in_order_and_merges_options():
    request = args.parse({
        "path": "/w/a.pdf",
        "outputPath": "/w/b.pdf",
        "options": {"format": "a5", "margin": "1cm"},
        "content": [
            {"type": "delete", "pageIndexes": [3, 1.0, 3]},
            {"type": "insert", "pageIndex": 2, "markdown": "# m", "pdfOptions": {"landscape": True, "format": "Letter"}},
            {"type": "insert", "pageIndex": 0, "sourcePdfPath": "/w/s.pdf"},
        ],
    })
    delete, markdown, source = request.operations
    assert delete == args.Delete((1, 3))
    assert markdown.page == args.PageOptions("Letter", True, (28.346,) * 4)
    assert (source.at, source.source, source.markdown, source.page.format) == (0, "/w/s.pdf", None, "A5")
    assert (request.source, request.target) == ("/w/a.pdf", "/w/b.pdf")


@pytest.mark.parametrize(("arguments", "message"), [
    ({"content": [{"type": "delete", "pageIndexes": [0]}]}, "Modifying a PDF needs outputPath"),
    ({"outputPath": "/w/./a.pdf", "content": [{"type": "delete", "pageIndexes": [0]}]}, "outputPath must differ from path"),
    ({"outputPath": "/w/b.txt", "content": [{"type": "delete", "pageIndexes": [0]}]}, "so outputPath must end in .pdf"),
    ({"outputPath": "/w/b.pdf", "content": []}, "content is an empty list of operations"),
    ({"outputPath": "/w/b.pdf", "content": [{"type": "delete", "pageIndexes": [0]}] * 101}, "at most 100 per call"),
    ({"outputPath": "/w/b.pdf", "content": [{"type": "insert", "pageIndex": 0, "markdown": "x" * 1_000_001}] * 2},
     "the markdown in content has 2,000,002 characters"),
])
def test_modify_requests_that_cannot_work_are_refused(arguments, message):
    with pytest.raises(ToolInputError, match=message):
        args.parse({"path": "/w/a.pdf"} | arguments)


def test_suggested_names_keep_the_folder():
    assert args.numbered("/w/report.pdf") == "/w/report_2.pdf"
    assert args.numbered("draft") == "draft_2.pdf"


# --- pdf_write_args: page options ----------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "expected"), [
    (None, args.PageOptions()),
    ({}, args.PageOptions()),
    ({"format": "tabloid"}, args.PageOptions("Tabloid")),
    ({"landscape": False}, args.PageOptions(landscape=False)),
    ({"margin": "1in"}, args.PageOptions(margin=(72.0,) * 4)),
    ({"margin": " 0.5 IN "}, args.PageOptions(margin=(36.0,) * 4)),
    ({"margin": ".5cm"}, args.PageOptions(margin=(14.173,) * 4)),
    ({"margin": "0"}, args.PageOptions(margin=(0.0,) * 4)),
    ({"margin": 0}, args.PageOptions(margin=(0.0,) * 4)),
    ({"margin": "96px"}, args.PageOptions(margin=(72.0,) * 4)),
    ({"margin": "6pc"}, args.PageOptions(margin=(72.0,) * 4)),
    ({"margin": {"top": "10mm", "left": "1in"}}, args.PageOptions(margin=(28.346, 56.693, 56.693, 72.0))),
])
def test_page_options_accept_formats_orientation_and_css_lengths(raw, expected):
    assert args.page_options(raw, "options") == expected


@pytest.mark.parametrize(("raw", "message"), [
    ({"pageSize": "A4", "printBackground": True}, "options has keys write_pdf does not use: pageSize, printBackground."),
    ({"format": "B7"}, "options.format must be one of A3, A4, A5, A6, Letter, Legal, Tabloid, Ledger, not 'B7'."),
    ({"format": 4}, "options.format must be one of"),
    ({"landscape": "yes"}, "options.landscape must be true or false, not 'yes'."),
    ({"margin": "12"}, 'options.margin must be a CSS length with a unit'),
    ({"margin": "12 furlongs"}, "options.margin must be a CSS length with a unit"),
    ({"margin": 12}, "options.margin must be a CSS length with a unit"),
    ({"margin": True}, "options.margin must be a CSS length with a unit"),
    ({"margin": "-1mm"}, "options.margin must be a CSS length with a unit"),
    ({"margin": "11in"}, "options.margin is '11in', more than 10 inches."),
    ({"margin": {"top": "1in", "inside": "2mm"}}, "options.margin takes top, right, bottom and left, not inside."),
    ({"margin": {"bottom": "x"}}, "options.margin.bottom must be a CSS length"),
])
def test_page_options_refuse_what_they_do_not_know(raw, message):
    with pytest.raises(ToolInputError) as caught:
        args.page_options(raw, "options")
    assert message in str(caught.value)


def test_page_option_params_carry_points_and_the_default_margin():
    assert args.PageOptions().params() == {"size": None, "landscape": None, "margin": [56.693] * 4}
    assert args.PageOptions("Letter", True, (1.0, 2.0, 3.0, 4.0)).params() == {
        "size": [612.0, 792.0], "landscape": True, "margin": [1.0, 2.0, 3.0, 4.0]
    }


def test_pdf_options_override_options_key_by_key():
    base = args.PageOptions("A4", True, (1.0,) * 4)
    assert base.merged(args.PageOptions()) == base
    assert base.merged(args.PageOptions(landscape=False)) == args.PageOptions("A4", False, (1.0,) * 4)
    assert base.merged(args.PageOptions("A5", None, (2.0,) * 4)) == args.PageOptions("A5", True, (2.0,) * 4)


# --- pdf_write_assets ------------------------------------------------------------------------------


@pytest.mark.parametrize(("src", "base", "expected"), [
    ("/abs/pic.png", "/w", assets.Location("file", "/abs/pic.png")),
    ("~/pic.png", "/w", assets.Location("file", "~/pic.png")),
    ("img/pic.png", "/w/docs", assets.Location("file", "/w/docs/img/pic.png")),
    ("img/pic.png", "", assets.Location("file", "img/pic.png")),
    ("my%20pic.png", "~/w", assets.Location("file", "~/w/my pic.png")),
    ("file:///abs/my%20pic.png", "/w", assets.Location("file", "/abs/my pic.png")),
    ("FILE://localhost/abs/pic.png", "/w", assets.Location("file", "/abs/pic.png")),
    ("http://example.com/a.png", "/w", assets.Location("url", "http://example.com/a.png")),
    ("HTTPS://example.com/a.png", "/w", assets.Location("url", "HTTPS://example.com/a.png")),
])
def test_sources_are_device_paths_or_urls_the_device_fetches(src, base, expected):
    assert assets.locate(src, base) == expected


@pytest.mark.parametrize(("src", "reason"), [
    ("ftp://example.com/a.png", "its ftp: address is not one write_pdf loads"),
    ("javascript:alert(1)", "its javascript: address is not one write_pdf loads"),
    ("//example.com/a.png", "it names another host"),
    ("file://server/share/a.png", "it is a file: URL on another host"),
])
def test_other_sources_are_not_loaded(src, reason):
    assert assets.locate(src, "/w").startswith(reason)


def test_assets_number_their_inputs_and_count_their_room():
    found = assets.Assets()
    found.take("a.png", b"12345")
    found.take("b.png", "not found on the device")
    found.take("c.png", b"678")
    assert found.inputs == {"image-0": b"12345", "image-1": b"678"}
    assert found.mapping == {"a.png": "image-0", "b.png": None, "c.png": "image-1"}
    assert found.missing == [("b.png", "not found on the device")]
    assert found.room == assets.MAX_TOTAL_BYTES - 8


def test_load_reasons_are_short():
    assert assets.reason(NotFound("test", "stat /x: no such file")) == "not found on the device"
    assert assets.reason(PolicyDenied("test", "denied")) == "the device's policy does not allow reading it"
    assert assets.reason(PermissionDenied("test", "denied")) == "the device's user may not read it"
    assert assets.reason(AgentInternalError("test", "dial tcp: refused")) == "dial tcp: refused"
    assert assets.reason(FileToolError("changed while read")) == "changed while read"
    assert assets.too_large(None, 100).startswith("it is larger than the 100 bytes left for images")
    assert assets.too_large(5000, 100).startswith("it is 5,000 bytes, more than the 100 bytes left")


# --- pdf_write_reply: checking results -------------------------------------------------------------


def good_created(**changes) -> Converted:
    data = {"pages": 2, "size": [595.28, 841.89], "missing": [["a.png", "why"]], "fonts": ["Comic Sans MS"]} | changes
    return Converted(data, {"out.pdf": b"%PDF-1.7 ..."})


def test_a_first_job_that_asks_for_images_gives_their_sources():
    written = ["# Doc\n\n![a](a.png)\n", "<img src='http://x/b.png'>"]
    assert reply.needs(Converted({"needs": ["a.png", "http://x/b.png"]}), written) == ["a.png", "http://x/b.png"]
    assert reply.needs(good_created(), written) is None
    assert reply.needs(Converted(None), written) is None


MANY = [f"p{i}.png" for i in range(reply.MAX_NEEDS + 1)]


@pytest.mark.parametrize("converted", [
    Converted({"needs": []}),
    Converted({"needs": "a.png"}),
    Converted({"needs": [1]}),
    Converted({"needs": ["x" * 4097]}),
    Converted({"needs": MANY}),
    Converted({"needs": ["a.png", "a.png"]}),
    Converted({"needs": [" a.png"]}),
    Converted({"needs": ["a\n.png"]}),
    Converted({"needs": ["data:image/png;base64,AA"]}),
    Converted({"needs": ["a.png"], "pages": 1}),
    Converted({"needs": ["a.png"]}, {"out.pdf": b"%PDF-"}),
])
def test_a_malformed_request_for_images_is_refused(converted):
    written = ["".join(f"![x]({src})\n" for src in MANY + ["x" * 4097, "a.png", " a.png", "data:image/png;base64,AA"])]
    with pytest.raises(SandboxError, match="invalid result"):
        reply.needs(converted, written)


WRITTEN_FORMS = [
    pytest.param('![t](plain.png "A title")', id="title"),
    pytest.param("![t](a&amp;b.png) ![t](c&#x26;d.png)", id="markdown-entities"),
    pytest.param('<img src="x&amp;y.png"><img src="&#47;abs&#x2F;path.png">', id="html-entities"),
    pytest.param("![t](my%20pic.png)", id="percent"),
    pytest.param("![t](<my pic.png>)", id="angle-brackets"),
    pytest.param("![t](under\\_score.png) ![t](pic\\(1\\).png) ![t](a\\\\b.png) ![t](\\<esc\\>.png)", id="backslash-escapes"),
    pytest.param("![t](img/sub.png) ![t](../up.png) ![t](~/home.png) ![t](file:///abs/f.png)", id="paths"),
    pytest.param('![ref][card] ![other][]\n\n[card]: ref.png "Title"\n[other]:<other.png>', id="reference-style"),
    pytest.param("<img alt=s src='single.png'><img src=unquoted.png><img src=slash.png/>", id="attribute-quoting"),
    pytest.param("![t](pic(1).png) ![t](pic.png (paren title))", id="parentheses"),
    pytest.param('<img src="br\neak.png"><img src=" \tpadded.png\n">', id="newlines-in-attributes"),
    pytest.param('<p>\t<img src="a\tb.png"></p>', id="tab-in-html"),
    pytest.param("![t](crlf.png)\r\n\r\n<img\r\nsrc='cr\r\nlf.png'>", id="crlf"),
    pytest.param("![t](space.png)\n   \n![t](after-blank.png)", id="blank-line-with-spaces"),
    pytest.param("![t](https://example.com/a.png?x=1&amp;y=2) ![t](http://h/p%2Fq.png)", id="urls"),
    pytest.param("![t](sp.png){: style='width:9px' }\n\n![t](attr.png){: src=attr-list.png }", id="attribute-lists"),
]


@pytest.mark.parametrize("written", WRITTEN_FORMS)
def test_every_source_the_converter_finds_was_written_by_the_caller(written):
    """Whatever the real converter asks for, the hub finds in the caller's text."""
    first = convert.create_pdf({"content.md": written.encode()}, {"page": PAGE, "assets": None})
    sources = first.data["needs"]
    assert sources
    assert reply.needs(first, [written]) == sources


def test_a_source_written_in_any_insert_counts():
    written = ["# One\n\n![a](one.png)", "plain text", "<img src='two.png'>"]
    assert reply.needs(Converted({"needs": ["two.png", "one.png"]}), written) == ["two.png", "one.png"]


@pytest.mark.parametrize("needs", [
    pytest.param(["secret.png"], id="named-in-prose"),
    pytest.param(["ecret.png"], id="part-of-a-word"),
    pytest.param(["card"], id="part-of-a-source"),
    pytest.param(["card.png", "/etc/passwd"], id="one-unwritten"),
    pytest.param(["~/.ssh/id_ed25519"], id="never-written"),
    pytest.param(["http://evil/x.png"], id="url-never-written"),
])
def test_a_source_the_caller_did_not_write_where_an_image_goes_is_refused(needs):
    written = ["# Doc\n\n![card](card.png)\n\nThe file secret.png is named but not shown."]
    with pytest.raises(SandboxError, match="invalid result"):
        reply.needs(Converted({"needs": needs}), written)


@pytest.mark.parametrize("text", [
    pytest.param('="' * 1_000_000, id="delimiters"),
    pytest.param(("the cat sat on a mat by the sea, " * 70_000)[:2_000_000], id="prose"),
])
def test_checking_unwritten_sources_stays_fast_on_the_largest_markdown(text):
    """The check runs in the hub's event loop: a worker asking for 100 sources that are not there, short ones
    that come up everywhere included, costs well under the 3 s allowed here on 2,000,000 characters."""
    needs = [chr(c) for c in range(ord("a"), ord("z") + 1)] + [f"x{i}" for i in range(74)]
    started = time.monotonic()
    with pytest.raises(SandboxError, match="invalid result"):
        reply.needs(Converted({"needs": needs}), [text])
    assert time.monotonic() - started < 3


def test_the_hub_cleans_sources_as_the_converter_and_markdown_do():
    """The hub cannot import the converter or markdown, so it keeps copies of what it needs from them."""
    converter = markdown.Markdown(extensions=convert.EXTENSIONS)
    assert set(reply.MARKDOWN_ESCAPES) == set(converter.ESCAPED_CHARS)
    assert reply.TAB_LENGTH == converter.tab_length
    assert (reply.URL_SPACE, reply.URL_DROPPED) == (convert.WHITESPACE, convert.TAB_OR_NEWLINE)
    assert (reply.MAX_NEEDS, reply.MAX_SOURCE) == (convert.MAX_NEEDS, convert.MAX_SOURCE)


def test_a_created_result_is_checked_and_kept():
    result = reply.created(good_created())
    assert (result.pages, result.size, result.missing, result.fonts) == (2, (595.28, 841.89), [("a.png", "why")], ["Comic Sans MS"])


@pytest.mark.parametrize("converted", [
    good_created(pages=0),
    good_created(pages=True),
    good_created(size=[595.28]),
    good_created(size=[0, 10]),
    good_created(size=["595", 10]),
    good_created(missing=[["a.png"]]),
    good_created(missing="a.png"),
    good_created(fonts=[3]),
    Converted({"pages": 1, "size": [1, 1], "missing": [], "fonts": [], "extra": 1}, {"out.pdf": b"%PDF-"}),
    Converted({"pages": 1, "size": [1, 1], "missing": [], "fonts": []}, {"out.pdf": b"<html>"}),
    Converted({"pages": 1, "size": [1, 1], "missing": [], "fonts": []}, {"out.pdf": b"%PDF-", "x": b""}),
    Converted({"pages": 1, "size": [1, 1], "missing": [], "fonts": []}, {}),
    Converted([1, 2]),
])
def test_a_malformed_created_result_is_refused(converted):
    with pytest.raises(SandboxError, match="invalid result"):
        reply.created(converted)


def modified_result(order, pages_count=None, original=4) -> Converted:
    data = {"pages": pages_count or len(order), "original_pages": original, "order": order, "missing": [], "fonts": []}
    return Converted(data, {"out.pdf": b"%PDF-1.7"})


def test_a_modified_result_gives_the_page_order():
    result = reply.modified(modified_result([[-1, 1], [0, 0], [-1, 3]]), operations=2)
    assert (result.pages, result.original_pages, result.order) == (3, 4, ((-1, 1), (0, 0), (-1, 3)))


@pytest.mark.parametrize("converted", [
    modified_result([[-1, 0]], pages_count=2),
    modified_result([[-1, 4]]),
    modified_result([[2, 0]]),
    modified_result([[-2, 0]]),
    modified_result([[0, -1]]),
    modified_result([[0, 0, 0]]),
    modified_result([[-1, "0"]]),
    modified_result([[-1, 0]], original=0),
])
def test_a_malformed_modified_result_is_refused(converted):
    with pytest.raises(SandboxError, match="invalid result"):
        reply.modified(converted, operations=2)


# --- pdf_write_reply: messages ---------------------------------------------------------------------


@pytest.mark.parametrize(("size", "name"), [
    ((595.28, 841.89), "A4 portrait"),
    ((841.89, 595.28), "A4 landscape"),
    ((612.0, 792.0), "Letter portrait"),
    ((1224.0, 792.0), "Tabloid landscape"),
    ((300.0, 300.0), "300 x 300 pt"),
])
def test_page_sizes_are_named_when_they_are_known(size, name):
    assert reply.page_size(size) == name


def test_the_page_order_is_told_in_runs():
    order = [(-1, 0), (-1, 1), (0, 0), (2, 0), (2, 1), (2, 2), (-1, 3), (-1, 2)]
    assert reply.page_order(order) == (
        "0-1: original pages 0-1; 2: content[0] page 0; 3-5: content[2] pages 0-2; 6: original page 3; 7: original page 2"
    )


def test_a_long_page_order_is_cut_with_a_count():
    order = [(-1, page) for page in range(0, 200, 2)]
    text = reply.page_order(order)
    assert text.count("original page") == 60 and text.endswith("; and 40 more runs")


def test_a_long_list_of_images_not_loaded_is_cut_with_a_count():
    missing = [(f"p{i}.png", "gone") for i in range(reply.SHOWN_MISSING + 7)]
    lines = reply.notes(missing, [])
    assert lines[1:] == [f"- p{i}.png: gone" for i in range(reply.SHOWN_MISSING)] + ["- and 7 more not listed here."]
    assert reply.notes(missing[:3], []) == ["Images not loaded (they are left out of the PDF):", "- p0.png: gone", "- p1.png: gone", "- p2.png: gone"]


def test_long_sources_are_shortened_and_paths_are_not():
    path = "/w/" + "d" * 200 + "/pic.png"
    assert reply.shown(path) == path
    assert reply.shown("data:image/png;base64," + "A" * 100) == "data:image/png;base64," + "A" * 35 + "..."
    assert reply.shown("x" * 400) == "x" * 297 + "..."


def test_the_created_message_names_what_happened():
    result = reply.created(good_created(pages=1))
    text = reply.created_message("/w/a.pdf", "mac1", 1234, result, [("b.png", "gone")] + result.missing,
                                 replaced=True, unused_path="/w/draft.pdf")
    assert text.splitlines() == [
        "Created /w/a.pdf on device mac1: 1 page, 1,234 bytes, first page A4 portrait.",
        "Replaced the file that was there.",
        "path (/w/draft.pdf) was not used: with markdown content, the PDF goes to outputPath.",
        "Images not loaded (they are left out of the PDF):",
        "- b.png: gone",
        "- a.png: why",
        f"Fonts not installed on the hub: Comic Sans MS. {reply.FONTS_NOTE}",
    ]


def test_the_modified_message_names_both_files():
    result = reply.modified(modified_result([[0, 0], [-1, 0]], original=1), operations=1)
    text = reply.modified_message("/w/b.pdf", "/w/a.pdf", "mac1", 99, result, [])
    assert text.splitlines() == [
        "Wrote /w/b.pdf on device mac1: 2 pages, 99 bytes, from /w/a.pdf (1 pages), which is unchanged.",
        "Page order, 0-based: 0: content[0] page 0; 1: original page 0.",
    ]


# --- pdf_write_convert: markdown, HTML and the page -----------------------------------------------


def test_markdown_becomes_html_with_tables_code_and_svg_blocks():
    html = convert.markdown_body(
        "# T\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n~~~py\nx = 1 < 2\n~~~\n\n<svg width=\"9\">\n<rect/>\n\n<circle/>\n</svg>\n"
    ).html
    assert "<h1>T</h1>" in html and "<td>1</td>" in html
    assert '<code class="language-py">x = 1 &lt; 2' in html
    assert '<svg width="9">\n<rect/>\n\n<circle/>\n</svg>' in html


def test_markdown_too_deep_to_convert_is_a_conversion_error(monkeypatch):
    def deep(self, text):
        raise RecursionError

    monkeypatch.setattr(convert.markdown.Markdown, "convert", deep)
    with pytest.raises(ConversionError, match="nested too deeply to convert"):
        convert.markdown_body("> > > x")


def test_image_sources_are_found_once_in_order_without_data_urls():
    bodies = [
        '<p><img src=" b.png\n"><img src="a.png"><image src="c.png"><img src="data:image/png;base64,AA"></p>',
        '<img src="a.png"><img><img src=""><svg><image href="d.png"/><img src="e.png"></svg><img src="' + "x" * 5000 + '">',
        '<template><img src="f.png"></template><textarea><img src="no.png"></textarea><table><img src="g.png">',
    ]
    assert convert.image_sources(map(convert.html_body, bodies)) == ["b.png", "a.png", "c.png", "e.png", "f.png", "g.png"]


def test_image_sources_are_the_images_the_renderer_sees():
    body = '<p><img src=" b.png\n"><svg><image href="d.png"/><img src="e.png"></svg><table><img src="g.png"><img src=x>'
    rendered = tinyhtml5.parse(convert.html_document(body, convert.Page(612.0, 792.0, (1.0,) * 4)), namespace_html_elements=False)
    assert list(convert.html_body(body).images) == [convert.clean_url(img.get("src")) for img in rendered.iter("img")]


def test_image_sources_stop_at_the_most_the_hub_is_asked_for():
    body = "".join(f'<img src="p{i}.png">' for i in range(convert.MAX_NEEDS + 50))
    assert convert.image_sources([convert.html_body(body)]) == [f"p{i}.png" for i in range(convert.MAX_NEEDS)]


def test_the_worker_and_the_hub_give_the_same_reason_for_images_past_the_limit():
    assert convert.TOO_MANY == assets.TOO_MANY


def test_the_document_puts_the_default_style_before_the_body():
    page = convert.Page(612.0, 792.0, (1.0, 2.0, 3.0, 4.0))
    html = convert.html_document("<p>x</p>", page)
    assert html.index("@page { size: 612.00pt 792.00pt; margin: 1.00pt 2.00pt 3.00pt 4.00pt; }") < html.index("<p>x</p>")


@pytest.mark.parametrize(("spec", "expected"), [
    (PAGE, (595.28, 841.89)),
    (PAGE | {"landscape": True}, (841.89, 595.28)),
    (PAGE | {"size": [1224.0, 792.0], "landscape": False}, (792.0, 1224.0)),
    (PAGE | {"size": [1224.0, 792.0], "landscape": True}, (1224.0, 792.0)),
])
def test_the_page_box_takes_the_size_and_turns_it_for_landscape(spec, expected):
    box = convert.page_box(spec, convert.DEFAULT_SIZE)
    assert (box.width, box.height) == expected


def test_margins_that_leave_no_room_are_refused():
    with pytest.raises(ConversionError, match="the margins leave less than 1 inch for content on a 298 x 420 pt page"):
        convert.page_box({"size": [297.64, 419.53], "landscape": None, "margin": [10, 120, 10, 120]}, convert.DEFAULT_SIZE)


# --- pdf_write_convert: images and URLs ------------------------------------------------------------


@pytest.mark.parametrize(("data", "expected"), [
    (CARD, ("image/png", "")),
    (fixture_bytes("images/testcard.jpg"), ("image/jpeg", "")),
    (fixture_bytes("images/animated.gif"), ("image/gif", "")),
    (fixture_bytes("images/testcard.webp"), ("image/webp", "")),
    (b'\xef\xbb\xbf  <?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"/>', ("image/svg+xml", "")),
    (b"<svg/>", ("image/svg+xml", "")),
    (b"<?xml version='1.0'?><html/>", ("", convert.NOT_AN_IMAGE)),
    (b"hello", ("", convert.NOT_AN_IMAGE)),
    (b"\x89PNG\r\n\x1a\n broken", ("image/png", "it is not a readable image")),
    (png_bytes(8, 8, declared=(60000, 60000)), ("image/png", convert.TOO_MANY_PIXELS)),
    (png_bytes(8, 8, declared=(10000, 5001)), ("image/png", convert.TOO_MANY_PIXELS)),
])
def test_images_are_recognised_by_their_bytes_and_bombs_are_refused(data, expected):
    with convert.image_limits():
        assert convert.sniff(data) == expected


def test_image_limits_restore_pillow_afterwards():
    from PIL import Image

    before = Image.MAX_IMAGE_PIXELS
    with convert.image_limits():
        assert Image.MAX_IMAGE_PIXELS == convert.MAX_PIXELS
    assert Image.MAX_IMAGE_PIXELS == before


def test_asset_files_resolve_each_source():
    files = convert.asset_files(
        {"image-0": CARD, "image-1": b"text"},
        {"ok.png": "image-0", "bad.png": "image-1", "gone.png": None},
    )
    assert files.served == {"image-0": (CARD, "image/png")}
    assert files.resolve("ok.png") == ("ubique-asset:image-0", "")
    assert files.resolve("bad.png") == (None, convert.NOT_AN_IMAGE)
    assert files.resolve("gone.png") == (None, "")
    assert files.resolve("other.png") == (None, convert.TOO_MANY)
    assert files.resolve("data:image/png;base64,AA") == (None, convert.NOT_A_DATA_URL)
    assert files.resolve("data:," + "x" * convert.MAX_DATA_URL)[1].startswith("it is a data: URL of 1,048,582 characters")
    assert files.resolve("/" + "x" * 4096) == (None, "its address is longer than 4,096 characters")


def data(payload: bytes, media_type: str = "image/png") -> str:
    return f"data:{media_type};base64," + base64.b64encode(payload).decode()


@pytest.mark.parametrize(("src", "expected"), [
    pytest.param(data(CARD), "", id="png"),
    pytest.param(data(b"<svg xmlns='http://www.w3.org/2000/svg'/>", "image/svg+xml"), "", id="svg"),
    pytest.param("data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'/%3E", "", id="svg-percent"),
    pytest.param(data(png_bytes(8, 8, declared=(10000, 10000))), "it has more than 50 megapixels", id="bomb"),
    pytest.param(data(b"hello, not an image"), convert.NOT_AN_IMAGE, id="text-labelled-png"),
    pytest.param("data:text/plain,hello", convert.NOT_AN_IMAGE, id="text"),
    pytest.param("data:image/png;base64,not*base64", convert.NOT_A_DATA_URL, id="bad-base64"),
    pytest.param("data:no-comma", convert.NOT_A_DATA_URL, id="no-comma"),
])
def test_a_data_url_is_kept_only_when_it_holds_an_image_the_renderer_may_show(src, expected):
    assert convert.data_source(src) == ((src, "") if not expected else (None, expected))


@pytest.mark.parametrize(("url", "expected"), [
    ("ubique-asset:image-0", (b"png bytes", "image/png")),
    ("UBIQUE-ASSET:image-0", (b"png bytes", "image/png")),
    ("ubique-asset:image-9", None),
    ("data:text/plain;base64,aGk=", (b"hi", "text/plain")),
    ("data:,hello%20you", (b"hello you", "text/plain")),
    ("data:image/png;base64,A", None),
    ("data:no-comma", None),
    ("data:," + "x" * convert.MAX_DATA_URL, None),
    ("http://127.0.0.1/x.png", None),
    ("https://example.com/x.png", None),
    ("file:///etc/passwd", None),
    ("ftp://example.com/x", None),
])
def test_the_renderer_serves_only_job_images_and_small_data_urls(url, expected):
    assert convert.served_url(url, {"image-0": (b"png bytes", "image/png")}) == expected


def test_the_url_fetcher_answers_served_urls_and_refuses_the_rest():
    fetcher = convert.job_fetcher({"image-0": (b"png bytes", "image/png")})
    response = fetcher.fetch("ubique-asset:image-0")
    assert (response.read(), response.content_type) == (b"png bytes", "image/png")
    for url in ("http://127.0.0.1:1/x", "file:///etc/hostname", "https://example.com"):
        with pytest.raises(convert.RefusedURL):
            fetcher(url)


def parsed(html: str):
    """The tree WeasyPrint builds for html (as document.etree_element)."""
    return tinyhtml5.parse(html, namespace_html_elements=False)


def test_images_are_linked_to_their_inputs_or_lose_their_source():
    root = parsed('<img src="ok.png"><img src=" gone.png" alt="g"><img src="bad.png"><img src="ok.png"><img>')
    files = convert.asset_files({"image-0": CARD, "image-1": b"x"}, {"ok.png": "image-0", "gone.png": None, "bad.png": "image-1"})
    assert convert.link_images(root, files) == [["bad.png", convert.NOT_AN_IMAGE]]
    assert [img.get("src") for img in root.iter("img")] == ["ubique-asset:image-0", None, None, "ubique-asset:image-0", None]


def test_the_images_left_out_are_listed_up_to_a_limit():
    body = "".join(f'<img src="p{i}.png">' for i in range(convert.MAX_MISSING + 30))
    missing = convert.link_images(parsed(body), convert.asset_files({}, {}))
    assert missing == [[f"p{i}.png", convert.TOO_MANY] for i in range(convert.MAX_MISSING)]


def test_long_sources_are_quoted_shortened():
    long_src = "data:," + "y" * convert.MAX_DATA_URL
    root = parsed(f'<img src="{long_src}">')
    [[quoted, _]] = convert.link_images(root, convert.asset_files({}, {}))
    assert quoted == long_src[:297] + "..."


# --- pdf_write_convert: fonts --------------------------------------------------------------------


def test_requested_fonts_come_from_style_elements_and_attributes():
    root = parsed(
        "<style>h1 { font-family: 'Fira Code', monospace !important } p{color:red}</style>"
        '<p style="font-family: Georgia, &quot;Times New Roman&quot;, serif">x</p>'
        '<svg><text style="FONT-FAMILY:Georgia">y</text></svg><style></style>'
    )
    assert convert.requested_fonts(root) == ["Fira Code", "Georgia", "Times New Roman"]
    assert convert.family_names(" sans-serif , 'A B' ,, inherit") == ["A B"]
    assert convert.family_names("x" * 500) == ["x" * (convert.MAX_FONT_NAME - 3) + "..."]


def test_missing_fonts_are_listed_up_to_a_limit():
    names = [f"No Such Font {i}" for i in range(convert.MAX_FONTS + 10)]
    assert convert.missing_fonts(names) == names[: convert.MAX_FONTS]


def test_installed_families_come_from_fontconfig():
    convert.render(convert.html_document("<p>warm up</p>", convert.page_box(PAGE, convert.DEFAULT_SIZE)), {}, {})
    families = convert.installed_families()
    assert {"dejavu sans", "liberation serif"} <= families
    assert convert.missing_fonts(["DejaVu Sans", "No Such Font 123"]) == ["No Such Font 123"]
    assert convert.missing_fonts([]) == []


# --- pdf_write_convert: create_pdf ---------------------------------------------------------------


def test_create_pdf_asks_for_images_then_renders_with_them():
    inputs = {"content.md": b"# Card\n\n![card](card.png)\n\n![gone](gone.png)\n\n<p style='font-family: Nope Sans'>n</p>"}
    first = convert.create_pdf(inputs, {"page": PAGE, "assets": None})
    assert first == Converted({"needs": ["card.png", "gone.png"]})
    second = convert.create_pdf(inputs | {"image-0": CARD}, {"page": PAGE, "assets": {"card.png": "image-0", "gone.png": None}})
    assert second.data == {"pages": 1, "size": [595.28, 841.89], "missing": [], "fonts": ["Nope Sans"]}
    assert texts(second.files["out.pdf"])[0].startswith("Card")


def test_create_pdf_without_images_renders_in_one_job():
    converted = convert.create_pdf({"content.md": "# Été ✓".encode()}, {"page": PAGE | {"landscape": True}, "assets": None})
    assert converted.data["size"] == [841.89, 595.28]
    assert texts(converted.files["out.pdf"]) == ["Été ✓"]


def test_html_deeper_than_the_renderer_manages_is_a_conversion_error():
    """WeasyPrint gives up at about 160 levels of blocks, with RecursionError, in well under a second."""
    with pytest.raises(ConversionError) as caught:
        convert.create_pdf({"content.md": b"<div>" * 400 + b"x"}, {"page": PAGE, "assets": None})
    assert str(caught.value) == convert.NESTED.format(what="lay out")


def test_html_past_the_depth_limit_is_refused_before_it_is_built_or_rendered(monkeypatch):
    def no_tree(*args, **kwargs):
        raise AssertionError("a tree was built")

    monkeypatch.setattr(tinyhtml5, "parse", no_tree)
    monkeypatch.setattr(convert, "render", no_tree)
    for operation in (convert.create_pdf, pages.modify_pdf):
        started = time.monotonic()
        with pytest.raises(ConversionError) as caught:
            operation(
                {"content.md": b"<div>" * 20_000, "markdown-0.md": b"<div>" * 20_000, "original.pdf": FOUR},
                {"page": PAGE, "assets": None, "operations": [{"type": "insert", "at": 0, "markdown": "markdown-0.md", "page": PAGE}]},
            )
        assert str(caught.value) == convert.TOO_DEEP
        assert time.monotonic() - started < 2
    assert convert.TOO_DEEP == (
        "the document is nested too deeply to lay out (more than 500 levels of elements); "
        "flatten its lists, quotes or HTML elements."
    )


def tree_depth(body: str) -> int:
    """How many levels of elements below <body> the HTML parser builds for body as the renderer reads it."""
    document = convert.html_document(body, convert.Page(612.0, 792.0, (1.0,) * 4))
    root = tinyhtml5.parse(document, namespace_html_elements=False).find("body")
    deepest, stack = 0, [(root, 0)]
    while stack:
        node, depth = stack.pop()
        deepest = max(deepest, depth)
        stack.extend((child, depth + 1) for child in node if child.tag is not ElementTree.Comment)
    return deepest


NESTINGS = {
    **{f"svg-{tag}": ("<svg>", f"<{tag}>") for tag in ("a", "tr", "td", "li", "p", "option", "input", "h1", "rt")},
    **{f"math-{tag}": ("<math>", f"<{tag}>") for tag in ("a", "tr", "td", "li", "p", "option")},
    "ul-li": ("", "<ul><li>"),
    "ol-li": ("", "<ol><li>"),
    "menu-li": ("", "<menu><li>"),
    "dl-dt-dd": ("", "<dl><dt><dd>"),
    "dl-dd": ("", "<dl><dd>"),
    "table": ("", "<table><tbody><tr><td>"),
    "table-implied": ("", "<table><tr><td>"),
    "table-caption": ("", "<table><caption>"),
    "select": ("", "<select><optgroup><option>"),
    "div-select": ("", "<div><select><optgroup><option></select>"),
    "ruby": ("", "<ruby><rtc><rt>"),
    "headings": ("", "<h1><div>"),
    "links": ("", "<a><div>"),
    "nobr": ("", "<nobr><div>"),
    "button": ("", "<button><div>"),
    "form": ("", "<form><div>"),
    "unclosed-cells": ("", "<div><table><tr><td></div>"),
    "html-in-svg": ("", "<svg><div></svg>"),
    "misnested-bold": ("", "<div><b><div></b>"),
    "formatting": ("", "<b><i><u><s>"),
    "p-b": ("", "<p><b>"),
    "mixed": ("", "<ul><li><table><tr><td><dl><dd><p><b><svg><a></svg>"),
    "blockquote-li": ("", "<blockquote><li><dd>"),
    "foster": ("", "<table><div><span>"),
    "form-closed-under-open-elements": ("", "<form><div></form>"),
    "adoption-agency": ("", "<big id=0><code id=1><span><div><a id=2><small></big>"),
    "formatting-reopened-at-the-end": ("", "<p><code id=1><div>"),
}
"""One repeating unit per way elements nest (or are kept from nesting) in HTML, SVG and MathML, after a head
written once."""
NESTING = [pytest.param(head, unit, id=name) for name, (head, unit) in NESTINGS.items()]


@pytest.mark.parametrize(("head", "unit"), NESTING)
def test_the_depth_scan_finds_the_depth_of_the_tree_the_parser_builds(head, unit):
    for count in (1, 3, 40):
        html = head + unit * count
        assert convert.scan_body(html, limit=10**6).depth == tree_depth(html), count


def past_the_limit(head: str, unit: str) -> str:
    count = 16
    while tree_depth(head + unit * count) <= convert.MAX_DEPTH:
        count *= 2
    return head + unit * count


@pytest.mark.parametrize(("head", "unit"), [case for case in NESTING if tree_depth(case.values[0] + case.values[1] * 40) >= 40])
def test_html_nested_past_the_limit_however_it_nests_is_refused(head, unit):
    with pytest.raises(ConversionError) as caught:
        convert.html_body(past_the_limit(head, unit))
    assert str(caught.value) == convert.TOO_DEEP


TAGS = (
    "div p span b i a u nobr li ul ol dl dt dd table tbody tr td th caption select option optgroup svg math "
    "foreignObject mi mtext h1 h2 button form ruby rt rp blockquote pre textarea title template object marquee "
    "big code em font s small strike strong tt"
).split()


def tag_soup(rng: random.Random, length: int) -> str:
    """Start and end tags, comments, text and void elements; some with an id, so formatting elements with
    different attributes pile up past the parser's limit of three alike."""
    pieces = []
    for _ in range(length):
        roll, tag = rng.random(), rng.choice(TAGS)
        if roll < 0.55:
            pieces.append(f"<{tag} id={rng.randrange(4)}>" if rng.random() < 0.3 else f"<{tag}>")
        elif roll < 0.85:
            pieces.append(f"</{tag}>")
        elif roll < 0.9:
            pieces.append("<!-->" if rng.random() < 0.5 else "<!-- c -->")
        else:
            pieces.append(rng.choice(("x", " ", "<br>", "<img src=i.png>", f"<{tag}/>")))
    return "".join(pieces)


def test_the_depth_scan_measures_the_tree_of_any_tag_soup():
    """Random mixes of the elements whose rules interact (formatting reconstruction, the adoption agency and
    its orphans, foster parenting, a form closed under open elements, breakouts from SVG and MathML, implied
    end tags), with a fixed seed: the scan finds the depth the parser builds, never less."""
    rng = random.Random(20261205)
    for _ in range(600):
        html = tag_soup(rng, rng.randrange(20, 400))
        assert convert.scan_body(html, limit=10**6).depth == tree_depth(html), html


@pytest.mark.parametrize("html", [
    "<div>" * (convert.MAX_DEPTH + 1),
    "<b>" * (convert.MAX_DEPTH + 1),
    "<div/>" * (convert.MAX_DEPTH + 1),
    "<ul><li>" * (convert.MAX_DEPTH // 2 + 1),
    "<div>" * 400_000,
])
def test_the_depth_scan_stops_past_the_limit(html):
    started = time.monotonic()
    with pytest.raises(ConversionError) as caught:
        convert.scan_body(html)
    assert str(caught.value) == convert.TOO_DEEP
    assert time.monotonic() - started < 1


def test_the_depth_scan_allows_the_limit_itself():
    assert convert.scan_body("<div>" * convert.MAX_DEPTH).depth == convert.MAX_DEPTH


# --- pdf_write_convert_pages ---------------------------------------------------------------------


def modify(operations, assets=None, **inputs):
    return pages.modify_pdf({"original.pdf": FOUR, **inputs}, {"operations": operations, "assets": assets})


def test_modify_pdf_applies_operations_in_order():
    converted = modify([
        {"type": "delete", "pages": [0, 2]},
        {"type": "insert", "at": 1, "pdf": "source-1.pdf"},
        {"type": "insert", "at": 0, "markdown": "markdown-2.md", "page": PAGE},
    ], **{"source-1.pdf": TWO, "markdown-2.md": b"# Cover"})
    assert converted.data == {
        "pages": 5, "original_pages": 4, "order": [[2, 0], [-1, 1], [1, 0], [1, 1], [-1, 3]], "missing": [], "fonts": [],
    }
    assert texts(converted.files["out.pdf"]) == ["Cover", "Original page 1", "Source page 0", "Source page 1", "Original page 3"]


def test_modify_pdf_asks_for_images_of_inserted_markdown_first():
    operations = [{"type": "insert", "at": 0, "markdown": "markdown-0.md", "page": PAGE}]
    md = {"markdown-0.md": b"![a](a.png) ![b](b.png)"}
    assert modify(operations, **md) == Converted({"needs": ["a.png", "b.png"]})
    converted = modify(operations, {"a.png": "image-0", "b.png": "image-1"}, **md, **{"image-0": CARD, "image-1": b"nope"})
    assert converted.data["missing"] == [["b.png", convert.NOT_AN_IMAGE]]
    assert converted.data["order"][0] == [0, 0]


@pytest.mark.parametrize(("operations", "message"), [
    ([{"type": "delete", "pages": [4]}], "content[0] (delete): page 4 does not exist; the document has 4 pages at that point (0 to 3)."),
    ([{"type": "delete", "pages": [0, 1, 2, 3]}], "content[0] (delete) would remove every page"),
    ([{"type": "insert", "at": 5, "pdf": "source-0.pdf"}], "content[0] (insert): pageIndex 5 is past the end"),
])
def test_modify_pdf_refuses_indexes_outside_the_document(operations, message):
    with pytest.raises(ConversionError) as caught:
        modify(operations, **{"source-0.pdf": TWO})
    assert str(caught.value).startswith(message)


@pytest.mark.parametrize(("data", "message"), [
    (FOUR[:1000], "it is not a readable PDF (PdfStreamError)."),
    (b"", "it is not a readable PDF (EmptyFileError)."),
    (fixture_bytes("pdf_write/encrypted.pdf"), "it is encrypted, and write_pdf does not change encrypted PDFs."),
])
def test_open_pdf_refuses_broken_and_encrypted_files(data, message):
    with pytest.raises(ConversionError) as caught:
        pages.open_pdf(data, "it")
    assert str(caught.value).startswith(message)


def test_a_pdf_without_pages_is_refused():
    writer = pypdf.PdfWriter()
    out = io.BytesIO()
    writer.write(out)
    with pytest.raises(ConversionError, match="has no pages"):
        pages.open_pdf(out.getvalue(), "content[1] (insert): its sourcePdfPath")


def blank(width, height, rotate=0) -> pypdf.PdfReader:
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width, height).rotate(rotate)
    out = io.BytesIO()
    writer.write(out)
    return pypdf.PdfReader(io.BytesIO(out.getvalue()))


@pytest.mark.parametrize(("reader", "expected"), [
    (blank(612, 792), (612.0, 792.0)),
    (blank(612, 792, rotate=90), (792.0, 612.0)),
    (blank(20, 20), convert.DEFAULT_SIZE),
    (blank(20000, 792), convert.DEFAULT_SIZE),
])
def test_new_pages_take_the_original_first_page_size_when_it_is_sane(reader, expected):
    assert pages.first_page_size(reader) == expected


def test_a_first_page_that_cannot_be_measured_gives_the_default_size():
    class Broken:
        @property
        def pages(self):
            raise pypdf.errors.PdfReadError("broken")

    assert pages.first_page_size(Broken()) == convert.DEFAULT_SIZE


def test_failures_while_cloning_copying_or_writing_are_conversion_errors(monkeypatch):
    def fail(*args, **kwargs):
        raise pypdf.errors.PdfReadError("damaged")

    reader = pages.open_pdf(FOUR, "it")
    edit = pages.Edit(pages.clone(reader), [[-1, i] for i in range(4)])
    monkeypatch.setattr(edit.writer, "insert_page", fail)
    with pytest.raises(ConversionError, match=r"content\[3\] \(insert\): its pages could not be copied \(PdfReadError\)"):
        edit.insert("content[3]", 0, pages.open_pdf(TWO, "it"), 3)
    monkeypatch.setattr(edit.writer, "write", fail)
    with pytest.raises(ConversionError, match=r"the result could not be written \(PdfReadError\)"):
        pages.pdf_bytes(edit.writer)
    monkeypatch.setattr(pages, "PdfWriter", fail)
    with pytest.raises(ConversionError, match=r"it is not a readable PDF \(PdfReadError\)"):
        pages.clone(reader)


def test_inspect_pdf_reports_text_sizes_and_drawn_images():
    rendered = convert.create_pdf(
        {"content.md": b"# One\n\n![c](c.png)\n\n<div style='page-break-before: always'></div>\n\nTwo", "image-0": CARD},
        {"page": PAGE, "assets": {"c.png": "image-0"}},
    )
    one, two = pages.inspect_pdf({"doc.pdf": rendered.files["out.pdf"]}, {}).data["pages"]
    assert one["text"].strip() == "One" and one["images"] == [[320, 240]]
    assert two["text"].strip() == "Two" and two["images"] == []
    assert [round(side) for side in one["size"]] == [595, 842]
