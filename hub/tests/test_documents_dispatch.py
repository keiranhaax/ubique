"""The file tools' dispatch by document format, through MCP against the real temporary agent.

What the dispatcher decides before a format's handler runs: .xls is refused for good, write_file and
edit_block never replace an image with text and send PDFs to write_pdf, and sheet, range, options and
content are checked by the format that receives them. What each format does with a file is tested in
its own files (test_documents_images*, _pdf_read*, _pdf_write*, _excel*, _docx*).
"""

import collections

import pytest

from conftest import fixture_bytes, png_bytes, put_fixture, serve_routes

XLS_FOR_GOOD = "will not support the legacy .xls format"


def test_get_file_info_on_an_image_is_the_plain_file_info(hub, workspace):
    path = put_fixture(workspace, "images/testcard.png")
    reply = hub.call("get_file_info", path=str(path))
    assert not reply.is_error
    assert f"size: {path.stat().st_size}" in reply.text
    assert "sheets" not in reply.text


# --- refused for good ------------------------------------------------------------------------------
# .xls by read_file, write_file and edit_block, and images by write_file and edit_block: see
# test_files_read.py and test_files_write.py.


def test_xls_with_excel_parameters_is_still_refused_for_good(hub, workspace):
    path = workspace / "old.xls"
    path.write_bytes(b"\xd0\xcf\x11\xe0 legacy workbook")
    reply = hub.call("edit_block", file_path=str(path), range="Sheet1!A1:A1", content=[["x"]])
    assert reply.is_error
    assert f"edit_block does not support .xls files ({path})" in reply.text
    assert XLS_FOR_GOOD in reply.text
    assert path.read_bytes() == b"\xd0\xcf\x11\xe0 legacy workbook"


def test_edit_block_does_not_edit_a_pdf_and_says_what_does(hub, workspace):
    path = workspace / "doc.pdf"
    path.write_bytes(b"%PDF-1.7\n")
    reply = hub.call("edit_block", file_path=str(path), old_string="a", new_string="b")
    assert reply.is_error
    assert f"edit_block does not edit PDF files ({path}): use write_pdf to insert or delete pages." in reply.text
    assert path.read_bytes() == b"%PDF-1.7\n"


# --- arguments that belong to other formats --------------------------------------------------------


def test_sheet_and_range_do_not_apply_to_an_image(hub, workspace):
    path = put_fixture(workspace, "images/testcard.png")
    reply = hub.call("read_file", path=str(path), sheet="Sheet1", range="A1:B2")
    assert reply.is_error
    assert f"read_file's sheet and range parameters do not apply to image files ({path})" in reply.text


def test_options_does_not_apply_to_an_image(hub, workspace):
    path = put_fixture(workspace, "images/testcard.png")
    reply = hub.call("read_file", path=str(path), options={"x": 1})
    assert reply.is_error
    assert "read_file's options parameter does not apply to image files" in reply.text


def test_sheet_and_range_are_refused_for_text_files(hub, workspace):
    path = workspace / "a.txt"
    path.write_text("x\n")
    reply = hub.call("read_file", path=str(path), sheet="Sheet1", range="A1:B2")
    assert reply.is_error
    assert reply.text.endswith(
        "read_file's sheet and range parameters are for Excel files and its options parameter for Excel and "
        "DOCX files, not for text files. For text files use offset and length."
    )


def test_a_format_checks_its_parameters_before_touching_the_file(hub, workspace):
    path = workspace / "missing" / "doc.docx"
    reply = hub.call("read_file", path=str(path), sheet="Sheet1")
    assert reply.is_error
    assert f"read_file's sheet parameter does not apply to DOCX files ({path})" in reply.text


def test_excel_takes_range_and_content_but_not_options_in_edit_block(hub, workspace):
    path = workspace / "missing" / "book.xlsx"
    reply = hub.call("edit_block", file_path=str(path), range="Sheet1!A1", content=[["x"]], options={"a": 1})
    assert reply.is_error
    assert f"edit_block's options parameter does not apply to Excel files ({path})" in reply.text


# --- documents behind isUrl ------------------------------------------------------------------------
# A document URL's kind comes from its Content-Type, else from its path: each format's own isUrl tests
# cover both ways (test_documents_images, _pdf_read, _excel_read, _docx).


DOCUMENT_ROUTES = {
    "/old-book": (200, "application/vnd.ms-excel", b"\xd0\xcf\x11\xe0 legacy workbook"),
    "/login.pdf": (200, "text/html", b"<html><body>please log in</body></html>"),
    "/gone.pdf": (404, "application/pdf", b"%PDF-1.7\n\x00\x01"),
}


@pytest.fixture(scope="module")
def doc_web():
    with serve_routes(DOCUMENT_ROUTES) as base:
        yield base


def test_a_text_page_behind_a_document_url_is_read_as_text(hub, doc_web):
    reply = hub.call("read_file", path=f"{doc_web}/login.pdf", isUrl=True)
    assert not reply.is_error
    assert "please log in" in reply.text


def test_an_http_error_on_a_document_url_is_reported_as_the_http_error(hub, doc_web):
    reply = hub.call("read_file", path=f"{doc_web}/gone.pdf", isUrl=True)
    assert reply.is_error
    assert "HTTP 404" in reply.text


# A URL that is not named like a document is first fetched for text; when it turns out to be a document cut
# at that cap, it is fetched again in full. The second answer is read only when it is a success of the same
# format: anything else is refused, never handed to the first answer's converter.

REPORT_PDF = "pdf/report.pdf"
"""15,591 bytes: cut at the text cap of a 3,000-character budget (12,000 bytes), so read_file fetches twice."""


@pytest.mark.parametrize(
    "second",
    [
        (500, "text/html", b"<html><body>internal error</body></html>"),
        (200, "text/html", b"<html><body>please log in</body></html>"),
        (200, "image/png", png_bytes(8, 8)),
        (200, "application/octet-stream", b"\x00\x01 not a document"),
    ],
    ids=["error-status", "html-page", "other-format", "untyped-bytes"],
)
def test_a_url_that_answers_differently_when_fetched_again_is_refused(make_hub, real_agent, second):
    served = collections.Counter()
    routes = {"/report": [(200, "application/pdf", fixture_bytes(REPORT_PDF)), second]}
    hub = make_hub(real_agent, response_chars=3000)
    with serve_routes(routes, served) as base:
        reply = hub.call("read_file", path=f"{base}/report", isUrl=True)
    assert served["/report"] == 2
    assert reply.is_error
    status, content_type, _ = second
    assert reply.text.startswith(f"{base}/report answered differently when the hub fetched it again in full")
    assert f"first HTTP 200, application/pdf; then HTTP {status}, {content_type}" in reply.text
    assert "Read it again" in reply.text


def test_a_cut_document_url_that_answers_the_same_way_again_is_read(make_hub, real_agent):
    served = collections.Counter()
    hub = make_hub(real_agent, response_chars=3000)
    with serve_routes({"/report": (200, "application/pdf", fixture_bytes(REPORT_PDF))}, served) as base:
        reply = hub.call("read_file", path=f"{base}/report", isUrl=True)
    assert served["/report"] == 2
    assert not reply.is_error, reply.text
    assert "## Page 1" in reply.text


def test_an_xls_url_is_refused_for_good(hub, doc_web):
    reply = hub.call("read_file", path=f"{doc_web}/old-book", isUrl=True)
    assert reply.is_error
    assert f"read_file does not support .xls files ({doc_web}/old-book)" in reply.text
    assert XLS_FOR_GOOD in reply.text
