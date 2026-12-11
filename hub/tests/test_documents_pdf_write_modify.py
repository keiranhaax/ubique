"""write_pdf through MCP, modifying a PDF: pages deleted and inserted (from markdown or from another PDF on
the device) into a new file, the original left as it was. Against the real agent and the real sandbox.

The originals are Ghostscript files (tests/fixtures/pdf_write/README.md): four Letter pages that read
"Original page 0" to "Original page 3", and two A5 pages that read "Source page 0" and "Source page 1".
"""

import io
import os

import pypdf
import pytest
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NumberObject, StreamObject

from conftest import png_bytes, put_fixture
from test_documents_pdf_write import agent_requests, first_job_asks_for, inspect, near, recording_server  # noqa: F401 (fixtures)
from ubique_hub.documents import pdf_write_reply
from ubique_hub.documents.transfer import MAX_DOCUMENT_BYTES

FOUR = "pdf_write/four-pages.pdf"
TWO = "pdf_write/two-pages-a5.pdf"
LETTER = (612.0, 792.0)
A5 = (419.53, 595.28)


def texts(data: bytes) -> list[str]:
    return [page["text"].strip() for page in inspect(data)]


@pytest.fixture
def original(workspace):
    return put_fixture(workspace, FOUR, "doc.pdf")


def modify(hub, original, operations, output_name="doc-edited.pdf", **arguments):
    target = original.parent / output_name
    reply = hub.call("write_pdf", path=str(original), outputPath=str(target), content=operations, **arguments)
    return reply, target


def test_the_reference_example_deletes_then_inserts_and_keeps_the_original(hub, original):
    before = original.read_bytes()
    reply, target = modify(hub, original, [
        {"type": "delete", "pageIndexes": [0, 2]},
        {"type": "insert", "pageIndex": 1, "markdown": "# New Page"},
    ])
    assert not reply.is_error, reply.text
    assert reply.text.startswith(f"Wrote {target} on device test: 3 pages, ")
    assert f"from {original} (4 pages), which is unchanged." in reply.text
    assert "Page order, 0-based: 0: original page 1; 1: content[1] page 0; 2: original page 3." in reply.text
    assert texts(target.read_bytes()) == ["Original page 1", "New Page", "Original page 3"]
    assert original.read_bytes() == before


def test_operations_run_in_order_each_on_the_result_of_the_ones_before(hub, original, workspace):
    source = put_fixture(workspace, TWO, "source.pdf")
    reply, target = modify(hub, original, [
        {"type": "insert", "pageIndex": 4, "sourcePdfPath": str(source)},
        {"type": "insert", "pageIndex": 0, "markdown": "# Cover"},
        {"type": "delete", "pageIndexes": [1, 6, 1]},
    ])
    assert not reply.is_error, reply.text
    assert "Page order, 0-based: 0: content[1] page 0; 1-3: original pages 1-3; 4: content[0] page 0." in reply.text
    pages = inspect(target.read_bytes())
    assert [page["text"].strip() for page in pages] == [
        "Cover", "Original page 1", "Original page 2", "Original page 3", "Source page 0"
    ]
    assert near(pages[0]["size"], LETTER)  # a markdown page takes the original's page size
    assert near(pages[4]["size"], A5)  # pages from another PDF keep their own


def test_options_and_pdf_options_shape_the_inserted_markdown_pages(hub, original):
    reply, target = modify(hub, original, [
        {"type": "insert", "pageIndex": 0, "markdown": "# Landscape"},
        {"type": "insert", "pageIndex": 5, "markdown": "# Small", "pdfOptions": {"format": "A5", "landscape": False}},
    ], options={"landscape": True})
    assert not reply.is_error, reply.text
    pages = inspect(target.read_bytes())
    assert len(pages) == 6 and [pages[0]["text"].strip(), pages[5]["text"].strip()] == ["Landscape", "Small"]
    assert near(pages[0]["size"], (792.0, 612.0))
    assert near(pages[5]["size"], A5)
    assert near(pages[1]["size"], LETTER)


def test_images_in_inserted_markdown_are_loaded_and_missing_ones_reported(hub, original, workspace):
    put_fixture(workspace, "images/testcard.png", "card.png")
    reply, target = modify(hub, original, [
        {"type": "insert", "pageIndex": 1, "markdown": "# Picture\n\n![card](card.png)\n\n![lost](lost.png)"},
    ])
    assert not reply.is_error, reply.text
    assert "lost.png: not found on the device" in reply.text
    pages = inspect(target.read_bytes())
    assert pages[1]["images"] == [[320, 240]] and "Picture" in pages[1]["text"]


def test_a_first_job_asking_for_a_source_no_insert_wrote_loads_nothing(hub, original, workspace, agent_requests, first_job_asks_for):
    put_fixture(workspace, "images/testcard.png", "card.png")
    put_fixture(workspace, "images/testcard.png", "secret.png")
    with recording_server({"/leak.png": png_bytes(4, 4)}) as (base, seen):
        first_job_asks_for(["card.png", f"{base}/leak.png"])
        reply, target = modify(hub, original, [
            {"type": "insert", "pageIndex": 0, "markdown": "![card](card.png)"},
            {"type": "insert", "pageIndex": 1, "markdown": "Nothing about secret.png or leak.png is shown here."},
        ])
    assert reply.is_error
    assert reply.text == pdf_write_reply.BAD_RESULT
    assert seen == []
    assert [request for request, _ in agent_requests] == ["fs_stat", "fs_stat", "fs_stat", "fs_read_bytes"]
    assert [path for _, path in agent_requests[2:]] == [str(original)] * 2
    assert not target.exists()


def heavy_pdf(mebibytes: int) -> bytes:
    """A one-page Letter PDF that draws an image of random pixels, about mebibytes MiB, stored uncompressed."""
    side = int((mebibytes * 2**20 / 3) ** 0.5)
    writer = pypdf.PdfWriter()
    page = writer.add_blank_page(612, 792)
    image = StreamObject()
    image.set_data(os.urandom(side * side * 3))
    image.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Image"),
        NameObject("/Width"): NumberObject(side),
        NameObject("/Height"): NumberObject(side),
        NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
        NameObject("/BitsPerComponent"): NumberObject(8),
    })
    content = StreamObject()
    content.set_data(b"q 612 0 0 792 0 0 cm /Im0 Do Q")
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/XObject"): DictionaryObject({NameObject("/Im0"): writer._add_object(image)}),
    })
    page[NameObject("/Contents")] = ArrayObject([writer._add_object(content)])
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def test_a_result_too_large_to_read_back_is_not_written(hub, workspace):
    big = workspace / "big.pdf"
    big.write_bytes(heavy_pdf(9))
    other = workspace / "other.pdf"
    other.write_bytes(heavy_pdf(9))
    reply, target = modify(hub, big, [{"type": "insert", "pageIndex": 1, "sourcePdfPath": str(other)}])
    assert reply.is_error
    assert f"The PDF for {target} on device test would be " in reply.text
    assert f"bytes, more than the {MAX_DOCUMENT_BYTES:,} bytes Ubique reads back as a document, so nothing was written." in reply.text
    assert not target.exists()


# --- outputPath ----------------------------------------------------------------------------------------


def test_output_path_is_required(hub, original):
    reply = hub.call("write_pdf", path=str(original), content=[{"type": "delete", "pageIndexes": [0]}])
    assert reply.is_error
    assert "Modifying a PDF needs outputPath, a new .pdf file for the result" in reply.text


def test_output_path_must_differ_from_path(hub, original):
    before = original.read_bytes()
    reply, _ = modify(hub, original, [{"type": "delete", "pageIndexes": [0]}], output_name="doc.pdf")
    assert reply.is_error
    assert "outputPath must differ from path: write_pdf keeps the original PDF unchanged" in reply.text
    assert original.read_bytes() == before


def test_an_existing_output_path_is_not_replaced(hub, original, workspace):
    existing = workspace / "taken.pdf"
    existing.write_bytes(b"%PDF-1.4 someone else's")
    reply, _ = modify(hub, original, [{"type": "delete", "pageIndexes": [0]}], output_name="taken.pdf")
    assert reply.is_error
    assert f"{existing} already exists on device test, so write_pdf did not replace it." in reply.text
    assert "Choose a new outputPath" in reply.text
    assert existing.read_bytes() == b"%PDF-1.4 someone else's"


# --- operations that do not fit the document ---------------------------------------------------------


@pytest.mark.parametrize(
    ("operations", "message"),
    [
        ([{"type": "insert", "pageIndex": 9, "markdown": "x"}],
         "content[0] (insert): pageIndex 9 is past the end; the document has 4 pages at that point, so pageIndex can be 0 to 4."),
        ([{"type": "delete", "pageIndexes": [1]}, {"type": "delete", "pageIndexes": [3]}],
         "content[1] (delete): page 3 does not exist; the document has 3 pages at that point (0 to 2)."),
        ([{"type": "delete", "pageIndexes": [0, 1, 2, 3]}],
         "content[0] (delete) would remove every page; a PDF needs at least one."),
    ],
)
def test_indexes_outside_the_document_are_errors_and_nothing_is_written(hub, original, operations, message):
    reply, target = modify(hub, original, operations)
    assert reply.is_error
    assert f"Cannot modify {original} on device test: {message}" in reply.text
    assert not target.exists()


@pytest.mark.parametrize(
    ("operation", "message"),
    [
        ({"type": "insert", "pageIndex": 0}, "content[0] (insert) needs exactly one of markdown"),
        ({"type": "insert", "pageIndex": 0, "markdown": "x", "sourcePdfPath": "/x.pdf"}, "content[0] (insert) needs exactly one of markdown"),
        ({"type": "insert", "pageIndex": 0, "sourcePdfPath": "/x.pdf", "pdfOptions": {"format": "A4"}},
         "content[0].pdfOptions applies to pages rendered from markdown"),
        ({"type": "insert", "pageIndex": -1, "markdown": "x"}, "content[0].pageIndex must be at least 0, not -1"),
        ({"type": "insert", "pageIndex": 1.5, "markdown": "x"}, "content[0].pageIndex must be a whole number, not 1.5"),
        ({"type": "delete", "pageIndexes": []}, "content[0] (delete) lists no pages in pageIndexes."),
        ({"type": "insert", "pageIndex": 0, "markdown": "x", "pdfOptions": {"size": "A4"}},
         "content[0].pdfOptions has a key write_pdf does not use: size."),
    ],
)
def test_malformed_operations_are_refused_before_any_work(hub, original, operation, message):
    reply, target = modify(hub, original, [operation])
    assert reply.is_error
    assert message in reply.text
    assert not target.exists()


def test_an_empty_list_of_operations_is_refused(hub, original):
    reply, _ = modify(hub, original, [])
    assert reply.is_error
    assert "content is an empty list of operations" in reply.text


def test_a_missing_source_pdf_names_its_operation(hub, original, workspace):
    reply, target = modify(hub, original, [
        {"type": "delete", "pageIndexes": [0]},
        {"type": "insert", "pageIndex": 0, "sourcePdfPath": str(workspace / "nope.pdf")},
    ])
    assert reply.is_error
    assert f"content[1] (insert): cannot read sourcePdfPath {workspace / 'nope.pdf'} on device test: not found on the device" in reply.text
    assert not target.exists()


# --- hostile and broken files ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("make", "message"),
    [
        (lambda fx: fx(FOUR)[: len(fx(FOUR)) // 2], "it is not a readable PDF (PdfStreamError)"),
        (lambda fx: b"just some text, not a PDF\n" * 10, "it is not a readable PDF (PdfStreamError)"),
        (lambda fx: b"", "it is not a readable PDF (EmptyFileError)"),
        (lambda fx: fx("pdf_write/encrypted.pdf"), "it is encrypted, and write_pdf does not change encrypted PDFs."),
    ],
    ids=["truncated", "text", "empty", "encrypted"],
)
def test_a_broken_or_encrypted_original_is_a_clear_error_and_the_hub_stays_healthy(hub, workspace, make, message):
    from conftest import fixture_bytes

    broken = workspace / "broken.pdf"
    broken.write_bytes(make(fixture_bytes))
    reply, target = modify(hub, broken, [{"type": "insert", "pageIndex": 0, "markdown": "# x"}])
    assert reply.is_error
    assert f"Cannot modify {broken} on device test: {message}" in reply.text
    assert not target.exists()
    good = put_fixture(workspace, FOUR, "good.pdf")
    again, out = modify(hub, good, [{"type": "delete", "pageIndexes": [0]}])
    assert not again.is_error, again.text
    assert texts(out.read_bytes()) == ["Original page 1", "Original page 2", "Original page 3"]


def test_an_encrypted_source_pdf_names_its_operation(hub, original, workspace):
    locked = put_fixture(workspace, "pdf_write/encrypted.pdf", "locked.pdf")
    reply, target = modify(hub, original, [{"type": "insert", "pageIndex": 0, "sourcePdfPath": str(locked)}])
    assert reply.is_error
    assert "content[0] (insert): its sourcePdfPath is encrypted, and write_pdf does not change encrypted PDFs." in reply.text
    assert not target.exists()


def test_a_page_tree_whose_count_lies_is_read_as_it_really_is(hub, workspace):
    from conftest import fixture_bytes

    lying = workspace / "lying.pdf"
    data = fixture_bytes(FOUR)
    assert data.count(b"/Count 4") == 1
    lying.write_bytes(data.replace(b"/Count 4", b"/Count 999999999"))
    reply, target = modify(hub, lying, [{"type": "delete", "pageIndexes": [3]}])
    assert not reply.is_error, reply.text
    assert texts(target.read_bytes()) == ["Original page 0", "Original page 1", "Original page 2"]
