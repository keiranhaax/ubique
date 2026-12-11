"""PDF through MCP: read_file and read_multiple_files on PDFs return markdown with page structure, the
embedded images and the renderings of pages without text, converted in the real sandbox and fitted to the
response budget. Fixtures are in tests/fixtures/pdf/ (see the README there); larger and hostile PDFs are
written at test time by pdf_file() below, which writes PDF syntax directly (no PDF library)."""

import base64
import io
import os
import time
import zlib

import pytest

from conftest import fixture_bytes, put_fixture, serve_routes

SIGNATURES = {"image/jpeg": b"\xff\xd8\xff", "image/webp": b"RIFF"}
IMAGE_LIMIT = 75_000


# --- PDFs written at test time -------------------------------------------------------------------


def pdf_file(
    pages: list[bytes | tuple[bytes, bytes]], xobjects: dict[bytes, bytes] | None = None, *, startxref: int | None = None
) -> bytes:
    """A PDF 1.4 file: one Helvetica font, one content stream per page (or a (filter, data) pair for an
    encoded one), and xobjects (name -> object body) in every page's resources. startxref replaces the real
    xref offset (a damaged file)."""
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    names = b" ".join(b"/%s %d 0 R" % (name, add(body)) for name, body in (xobjects or {}).items())
    pages_id = len(objects) + 1 + 2 * len(pages)
    kids = []
    for content in pages:
        encoding, data = content if isinstance(content, tuple) else (b"", content)
        filter_entry = b" /Filter " + encoding if encoding else b""
        stream = add(b"<< /Length %d%s >>\nstream\n" % (len(data), filter_entry) + data + b"\nendstream")
        resources = b"<< /Font << /F1 %d 0 R >> /XObject << %s >> >>" % (font, names)
        kids.append(add(b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 612 792] /Resources %s /Contents %d 0 R >>" % (pages_id, resources, stream)))
    add(b"<< /Type /Pages /Kids [" + b" ".join(b"%d 0 R" % kid for kid in kids) + b"] /Count %d >>" % len(kids))
    catalog = add(b"<< /Type /Catalog /Pages %d 0 R >>" % pages_id)
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % number + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    out.write(b"".join(b"%010d 00000 n \n" % offset for offset in offsets))
    out.write(b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, catalog, startxref or xref))
    return out.getvalue()


def text_page(*lines: str) -> bytes:
    """A content stream showing each line in Helvetica, top to bottom."""
    shown = b"".join(b"(%s) Tj 0 -14 Td " % line.encode("latin-1") for line in lines)
    return b"BT /F1 11 Tf 72 740 Td " + shown + b"ET"


def draw(name: bytes, x: int = 72, y: int = 300, width: int = 300, height: int = 200) -> bytes:
    return b"q %d 0 0 %d %d %d cm /%s Do Q" % (width, height, x, y, name)


def image_object(width: int, height: int, data: bytes, colour: bytes = b"/DeviceRGB") -> bytes:
    """An image XObject with Flate-compressed samples (8 bits per component)."""
    return (
        b"<< /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace %s /BitsPerComponent 8 "
        b"/Filter /FlateDecode /Length %d >>\nstream\n" % (width, height, colour, len(data)) + data + b"\nendstream"
    )


def noise_image(width: int, height: int) -> bytes:
    return image_object(width, height, zlib.compress(os.urandom(width * height * 3), 1))


def flat_image(width: int, height: int, gray: int = 90) -> bytes:
    """A large grey image that compresses to almost nothing (every sample is decoded when it is drawn)."""
    packer = zlib.compressobj(6)
    row = bytes([gray]) * width
    data = b"".join(packer.compress(row) for _ in range(height)) + packer.flush()
    return image_object(width, height, data, b"/DeviceGray")


def total_size(reply) -> int:
    return sum(len(block.text) if block.type == "text" else len(block.data) for block in reply.content)


def images_ok(reply) -> list[bytes]:
    """The image blocks' bytes, each checked: a known signature, at most 1568 px a side, within 75,000."""
    from PIL import Image  # the test process may decode; the hub process never does

    shown = []
    for mime, data in reply.images:
        assert data.startswith(SIGNATURES[mime])
        assert len(base64.b64encode(data)) <= IMAGE_LIMIT
        with Image.open(io.BytesIO(data)) as image:
            assert max(image.size) <= 1568
        shown.append(data)
    return shown


def header(path, rest: str) -> str:
    return f"{opening(path, rest)}]"


def opening(path, rest: str) -> str:
    """The start of the header line, for checks that do not spell out all of it."""
    return f"[PDF {path} on device test: {rest}"


# --- text and page structure ---------------------------------------------------------------------


def test_read_file_returns_the_text_of_every_page_as_markdown(hub, workspace):
    path = put_fixture(workspace, "pdf/handwritten.pdf")
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error, reply.text
    assert reply.images == []
    assert reply.text.startswith(header(path, "2 pages. Pages 1-2 are below (offset=0, 2 pages). That is the end of the document.") + "\n\n## Page 1\n\nHandwritten PDF fixture\n")
    assert "\nWords spaced by kerning, not by spaces.\n" in reply.text
    assert "\nThe final floor plan uses the fi and fl ligature glyphs.\n" in reply.text
    assert "\nThis line ends with a hyphen-\nated word that continues on the next line.\n" in reply.text
    assert "\nName Age City\nAlice 31 Paris\nBob 42 Oslo\n\n## Page 2\n\nSecond page: the end of the handwritten fixture." in reply.text
    assert "\r" not in reply.text


def test_a_weasyprint_report_keeps_ligatures_tables_and_column_order(hub, workspace):
    path = put_fixture(workspace, "pdf/report.pdf")
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error, reply.text
    text = reply.text
    assert "The official financial figures flow from the affiliate offices." in text
    assert "Region Q1 Q2\nNorth 1,200 1,350\nSouth 980 1,010" in text
    assert text.index("Left column: the first topic,") < text.index("Right column: the second\ntopic")
    assert [line for line in text.split("\n") if line.startswith("## Page")] == [f"## Page {n}" for n in range(1, 5)]


def test_offset_and_length_page_through_pages(hub, workspace):
    path = put_fixture(workspace, "pdf/ghostscript.pdf")
    reply = hub.call("read_file", path=str(path), offset=1, length=1)
    assert not reply.is_error, reply.text
    assert reply.text == (
        header(path, "3 pages. Page 2 is below (offset=1). 1 more page follows: read_file with offset=2 continues.")
        + "\n\n## Page 2\n\nPage two of the Ghostscript file."
    )


def test_offset_and_length_cover_the_rest_of_the_document(hub, workspace):
    path = put_fixture(workspace, "pdf/ghostscript.pdf")
    reply = hub.call("read_file", path=str(path), offset=1, length=50)
    assert reply.text.startswith(header(path, "3 pages. Pages 2-3 are below (offset=1, 2 pages). That is the end of the document."))
    assert "## Page 1" not in reply.text
    assert reply.text.endswith("## Page 3\n\nPage three of the Ghostscript file.")


def test_a_negative_offset_reads_the_last_pages_and_ignores_length(hub, workspace):
    path = put_fixture(workspace, "pdf/ghostscript.pdf")
    reply = hub.call("read_file", path=str(path), offset=-2, length=1)
    assert reply.text.startswith(header(path, "3 pages. Pages 2-3 are below (offset=1, 2 pages). That is the end of the document."))
    assert "## Page 2" in reply.text and "## Page 3" in reply.text


def test_a_negative_offset_larger_than_the_document_reads_it_all(hub, workspace):
    path = put_fixture(workspace, "pdf/ghostscript.pdf")
    reply = hub.call("read_file", path=str(path), offset=-10)
    assert reply.text.startswith(opening(path, "3 pages. Pages 1-3 are below (offset=0, 3 pages). That is the end of the document."))


def test_an_offset_past_the_last_page_says_which_offsets_exist(hub, workspace):
    path = put_fixture(workspace, "pdf/ghostscript.pdf")
    reply = hub.call("read_file", path=str(path), offset=3)
    assert not reply.is_error
    assert reply.text == header(
        path,
        "3 pages. Offset 3 is past the last page (offset 2). Use an offset from 0 to 2, or a negative offset "
        "such as -1 for the last page.",
    )


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"offset": 1.5}, "offset must be a whole number, not 1.5"),
        ({"length": 0}, "length must be at least 1, not 0"),
        ({"length": 2.5}, "length must be a whole number, not 2.5"),
        ({"sheet": "Sheet1"}, "read_file's sheet parameter does not apply to PDF files"),
        ({"options": {"password": "x"}}, "read_file's options parameter does not apply to PDF files"),
    ],
)
def test_bad_arguments_are_refused_before_the_file_is_read(hub, workspace, arguments, message):
    reply = hub.call("read_file", path=str(workspace / "missing.pdf"), **arguments)
    assert reply.is_error
    assert message in reply.text


def test_a_missing_pdf_is_the_agents_not_found(hub, workspace):
    reply = hub.call("read_file", path=str(workspace / "missing.pdf"))
    assert reply.is_error
    assert "missing.pdf" in reply.text
    assert "still being built" not in reply.text


# --- images and pages without text ---------------------------------------------------------------


def test_an_embedded_image_is_shown_after_its_page_text(hub, workspace):
    path = put_fixture(workspace, "pdf/report.pdf")
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error, reply.text
    assert len(images_ok(reply)) == 1
    kinds = [block.type for block in reply.content]
    assert kinds == ["text", "image", "text"]
    first, rest = reply.content[0].text, reply.content[2].text
    assert first.startswith(header(path, "4 pages. Pages 1-4 are below (offset=0, 4 pages). That is the end of the document. 1 image shown."))
    assert "## Page 1\n\nUbique test report" in first
    assert first.endswith("Figure 1: a bar chart drawn by Pillow.\n\n[Page 1, image 1: 360x220 pixels]")
    assert rest.startswith("## Page 2\n\nLeft column: the first topic,")
    from PIL import Image

    mime, data = reply.images[0]
    with Image.open(io.BytesIO(data)) as chart:
        assert (mime, chart.size, chart.mode) == ("image/webp", (360, 220), "RGBA")  # its transparency kept


def test_a_page_without_a_text_layer_is_shown_as_a_rendering(hub, workspace):
    path = put_fixture(workspace, "pdf/scan.pdf")
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error, reply.text
    (image,) = images_ok(reply)
    from PIL import Image

    with Image.open(io.BytesIO(image)) as rendered:
        width, height = rendered.size
    assert height == 1568
    assert reply.text == (
        header(path, "1 page. Page 1 is below (offset=0). That is the end of the document. 1 image shown.")
        + f"\n\n## Page 1\n\n[Page 1 has no text layer (a scan or a drawing), so it is shown as an image, rendered at {width}x{height} pixels]"
    )


def test_an_empty_page_says_so(hub, workspace):
    path = workspace / "blank.pdf"
    path.write_bytes(pdf_file([b"", text_page("After the blank page.")]))
    reply = hub.call("read_file", path=str(path))
    assert "## Page 1\n\n[Page 1 is empty]\n\n## Page 2\n\nAfter the blank page." in reply.text
    assert reply.images == []


def test_many_images_share_the_budget_and_the_rest_are_counted_with_a_hint(hub, workspace):
    xobjects = {b"Im%d" % i: noise_image(500, 400) for i in range(12)}
    pages = [text_page("Gallery page one.") + b" ".join(draw(b"Im%d" % i, y=40 + 50 * i, height=40) for i in range(12))]
    pages.append(text_page("Second page."))
    path = workspace / "gallery.pdf"
    path.write_bytes(pdf_file(pages, xobjects))
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error, reply.text
    shown = images_ok(reply)
    assert 2 <= len(shown) < 12
    assert total_size(reply) <= 100_000
    left = 12 - len(shown)
    assert f"[Page 1 has {left} more images not shown: {left} left out at the response limit (read_file with offset=0, length=1 shows this page alone)]" in reply.text
    assert f"{len(shown)} images shown, {left} left out at the response or time limit" in reply.text
    assert "Truncated by the Ubique hub" not in reply.text


def test_an_image_repeated_on_every_page_is_shown_once(hub, workspace):
    logo = {b"Logo": noise_image(200, 80)}
    pages = [text_page(f"Letter page {n}.") + draw(b"Logo", y=700, width=100, height=40) for n in range(1, 4)]
    path = workspace / "letter.pdf"
    path.write_bytes(pdf_file(pages, logo))
    reply = hub.call("read_file", path=str(path))
    assert len(images_ok(reply)) == 1
    assert "[Page 1, image 1: 200x80 pixels]" in reply.text
    assert "[Page 2 has 1 more image not shown: 1 the same as an image shown above]" in reply.text
    assert "[Page 3 has 1 more image not shown: 1 the same as an image shown above]" in reply.text


def test_tiny_images_are_counted_not_shown(hub, workspace):
    dots = {b"Dot%d" % i: noise_image(8, 8) for i in range(3)}
    page = text_page("A list with bullets.") + b" ".join(draw(b"Dot%d" % i, y=600 - 20 * i, width=6, height=6) for i in range(3))
    path = workspace / "bullets.pdf"
    path.write_bytes(pdf_file([page], dots))
    reply = hub.call("read_file", path=str(path))
    assert reply.images == []
    assert "[Page 1 has 3 more images not shown: 3 too small to matter (fewer pixels than 32x32)]" in reply.text


def test_an_enormous_image_is_reported_not_decoded(hub, workspace):
    huge = {b"Huge": image_object(60000, 60000, zlib.compress(b"\x00" * 4096))}
    path = workspace / "enormous.pdf"
    path.write_bytes(pdf_file([text_page("A page with a huge picture.") + draw(b"Huge"), draw(b"Huge")], huge))
    started = time.monotonic()
    reply = hub.call("read_file", path=str(path))
    assert time.monotonic() - started < 20
    assert not reply.is_error, reply.text
    assert reply.images == []
    assert "[Page 1 has 1 more image not shown: 1 over the 500-megapixel limit]" in reply.text
    assert (
        "[Page 2 has no text layer (a scan or a drawing), and its image is not shown: it holds an image of "
        "60,000x60,000 pixels, over the 500-megapixel limit]"
    ) in reply.text


def test_a_large_image_is_downscaled_inside_the_workers_memory_limit(hub, workspace):
    """300 megapixels decode to 300 MB at full size; pdfium draws them at the size shown instead."""
    big = {b"Big": flat_image(20000, 15000)}
    pages = [text_page("A 300-megapixel poster.") + draw(b"Big", y=40, width=500, height=375), draw(b"Big", y=40, width=540, height=700)]
    path = workspace / "poster.pdf"
    path.write_bytes(pdf_file(pages, big))
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error, reply.text
    assert len(images_ok(reply)) == 2
    assert "[Page 1, image 1: 20,000x15,000 pixels, shown at 1568x1176]" in reply.text
    assert "[Page 2 has no text layer (a scan or a drawing), so it is shown as an image, rendered at" in reply.text


# --- budgets ---------------------------------------------------------------------------------------


def test_a_long_document_stops_at_the_response_limit_with_the_offset_that_continues(hub, workspace):
    pages = [text_page(*(f"Page {n} line {i}: " + "words " * 12 for i in range(30))) for n in range(1, 41)]
    path = workspace / "long.pdf"
    path.write_bytes(pdf_file(pages))
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error
    assert len(reply.text) <= 100_000
    shown = [line for line in reply.text.split("\n") if line.startswith("## Page ")]
    last = len(shown)
    assert 10 < last < 40
    assert reply.text.startswith(header(path, f"40 pages. Pages 1-{last} are below (offset=0, {last} pages). The response limit was reached; read_file with offset={last} continues."))
    following = hub.call("read_file", path=str(path), offset=last, length=1)
    assert f"## Page {last + 1}\n\nPage {last + 1} line 0:" in following.text


def test_a_page_longer_than_the_response_limit_is_cut_and_says_so(make_hub, real_agent, workspace):
    hub = make_hub(real_agent, response_chars=6000)
    path = workspace / "dense.pdf"
    path.write_bytes(pdf_file([text_page(*(f"Dense line {i} " + "x" * 60 for i in range(150))), text_page("Next page.")]))
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error
    assert len(reply.text) <= 6000
    assert "Truncated by the Ubique hub" not in reply.text
    assert "[The text of page 1 is cut here: it has 11," in reply.text
    assert "read_file with offset=1 continues" in reply.text


def test_the_reply_fits_a_small_budget_with_its_images(make_hub, real_agent, workspace):
    hub = make_hub(real_agent, response_chars=30_000)
    path = put_fixture(workspace, "pdf/scan.pdf")
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error, reply.text
    assert len(images_ok(reply)) == 1
    assert total_size(reply) <= 30_000


def test_a_rendering_too_large_for_a_small_budget_is_left_out_with_a_reason(make_hub, real_agent, workspace):
    hub = make_hub(real_agent, response_chars=8000)
    path = put_fixture(workspace, "pdf/scan.pdf")
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error
    assert reply.images == []
    assert "[Page 1 has no text layer (a scan or a drawing), and its image is not shown: the response limit was reached]" in reply.text
    assert "0 images shown, 1 left out at the response or time limit" in reply.text


def test_a_budget_too_small_for_any_page_says_how_to_read_it(make_hub, real_agent, workspace):
    hub = make_hub(real_agent, response_chars=1000)
    path = put_fixture(workspace, "pdf/handwritten.pdf")
    reply = hub.call("read_file", path=str(path))
    assert reply.is_error
    assert f"no room to show {path}" in reply.text


def form_object(content: bytes, resources: dict[bytes, int]) -> bytes:
    """A form XObject drawing content, with the XObjects it uses given by object number."""
    names = b" ".join(b"/%s %d 0 R" % (name, number) for name, number in resources.items())
    return (
        b"<< /Type /XObject /Subtype /Form /BBox [0 0 612 792] /Resources << /XObject << %s >> >> /Length %d >>\n"
        b"stream\n" % (names, len(content)) + content + b"\nendstream"
    )


def slow_pages(count: int) -> bytes:
    """Pages that each draw 10,000 tiny images through two nested forms (100 rows of 100 dots): a few
    hundred bytes a page, about a tenth of a second each for pdfium to lay out."""
    dots = b" ".join(b"q 2 0 0 2 %d 100 cm /Dot Do Q" % (i * 5) for i in range(100))
    rows = b" ".join(b"q 1 0 0 1 0 %d cm /Row Do Q" % (i * 5) for i in range(100))
    xobjects = {b"Dot": noise_image(8, 8), b"Row": form_object(dots, {b"Dot": 2}), b"Grid": form_object(rows, {b"Row": 3})}
    return pdf_file([text_page("x") + b" q /Grid Do Q" for _ in range(count)], xobjects)


def test_a_tight_time_budget_stops_at_a_page_with_the_offset_that_continues(make_hub, real_agent, workspace):
    hub = make_hub(real_agent, wall_time_s=5)
    path = workspace / "slow.pdf"
    path.write_bytes(slow_pages(200))
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error, reply.text
    first_line = reply.text.split("\n", 1)[0]
    last = sum(1 for line in reply.text.split("\n") if line.startswith("## Page "))
    assert 1 < last < 200
    assert first_line == header(path, f"200 pages. Pages 1-{last} are below (offset=0, {last} pages). The time limit was reached; read_file with offset={last} continues.")
    assert "[Page 1 has 10,000 more images not shown: 10,000 too small to matter (fewer pixels than 32x32)]" in reply.text


def test_thousands_of_pages_page_quickly_within_the_limits(hub, workspace):
    pages = [text_page(f"Page {n} of the long file.") for n in range(1, 3001)]
    path = workspace / "thousands.pdf"
    path.write_bytes(pdf_file(pages))
    started = time.monotonic()
    reply = hub.call("read_file", path=str(path))
    assert time.monotonic() - started < 30
    assert not reply.is_error
    assert len(reply.text) <= 100_000
    assert reply.text.startswith(opening(path, "3,000 pages. Pages 1-"))
    assert "The response limit was reached; read_file with offset=" in reply.text.split("\n", 1)[0]
    tail = hub.call("read_file", path=str(path), offset=-2)
    assert tail.text.startswith(header(path, "3,000 pages. Pages 2999-3000 are below (offset=2998, 2 pages). That is the end of the document."))
    assert tail.text.endswith("## Page 3000\n\nPage 3000 of the long file.")


# --- hostile and broken files ---------------------------------------------------------------------


def test_a_pdf_with_a_password_is_refused_with_a_way_out(hub, workspace):
    path = put_fixture(workspace, "pdf/encrypted.pdf")
    reply = hub.call("read_file", path=str(path))
    assert reply.is_error
    assert f"Cannot read {path} on device test: it is protected by a password" in reply.text
    assert "behind a password" not in reply.text


def test_a_pdf_restricted_only_by_its_owner_is_read(hub, workspace):
    path = put_fixture(workspace, "pdf/restricted.pdf")
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error, reply.text
    assert "Restricted, but readable without a password." in reply.text


NOT_READABLE = "it is not a readable PDF: the file is damaged, cut short or not a PDF."


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (fixture_bytes("pdf/broken.pdf"), NOT_READABLE),
        (b"%PDF-1.7\n" + b"\x00garbage" * 50, NOT_READABLE),
        (b"just some text, not a PDF\n", NOT_READABLE),
        (b"", NOT_READABLE),
        (pdf_file([]), "it has no pages."),
    ],
    ids=["truncated", "garbage", "text", "empty", "no-pages"],
)
def test_a_broken_pdf_is_an_error_not_a_crash(hub, workspace, data, message):
    path = workspace / "broken.pdf"
    path.write_bytes(data)
    reply = hub.call("read_file", path=str(path))
    assert reply.is_error
    assert reply.text == f"Cannot read {path} on device test: {message}"
    assert hub.call("list_devices").is_error is False


def test_a_damaged_cross_reference_table_is_repaired(hub, workspace):
    path = workspace / "damaged-xref.pdf"
    path.write_bytes(pdf_file([text_page("Still readable.")], startxref=5))
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error, reply.text
    assert "Still readable." in reply.text


def test_a_compressed_content_bomb_is_an_error_and_the_hub_carries_on(hub, workspace):
    """5 MB of zlib that pdfium would inflate to 1 GiB of content: the worker runs out of its address space."""
    packer = zlib.compressobj(1)
    bomb = b"".join(packer.compress(b" " * (1 << 20)) for _ in range(1024)) + packer.flush()
    path = workspace / "bomb.pdf"
    path.write_bytes(pdf_file([(b"/FlateDecode", bomb)]))
    reply = hub.call("read_file", path=str(path))
    assert reply.is_error
    assert "768 MiB" in reply.text
    assert hub.call("read_file", path=str(put_fixture(workspace, "pdf/handwritten.pdf"))).is_error is False


def test_the_audit_and_the_log_keep_a_marker_not_the_page_image(make_hub, real_agent, workspace, caplog):
    import logging
    import sqlite3

    caplog.set_level(logging.DEBUG)
    hub = make_hub(real_agent)
    reply = hub.call("read_file", path=str(put_fixture(workspace, "pdf/scan.pdf")))
    encoded = reply.content[1].data
    database = sqlite3.connect(hub.settings.state_dir / "audit.sqlite3")
    try:
        stored = " ".join(str(value) for row in database.execute("SELECT * FROM calls WHERE tool = 'read_file'") for value in row)
    finally:
        database.close()
    assert f"[image/jpeg image, {len(encoded)} base64 characters]" in stored
    assert encoded[:200] not in stored
    assert encoded[:200] not in caplog.text


# --- isUrl -----------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def pdf_web():
    routes = {
        "/files/guide.pdf": (200, "application/octet-stream", fixture_bytes("pdf/ghostscript.pdf")),
        "/download": (200, "application/pdf", fixture_bytes("pdf/handwritten.pdf")),
    }
    with serve_routes(routes) as base:
        yield base


def test_a_pdf_url_is_fetched_on_the_device_and_read(hub, pdf_web):
    url = f"{pdf_web}/files/guide.pdf"
    reply = hub.call("read_file", path=url, isUrl=True)
    assert not reply.is_error, reply.text
    assert reply.text.startswith(opening(url, "3 pages. Pages 1-3 are below (offset=0, 3 pages)."))


def test_a_pdf_url_known_by_its_content_type_pages_with_offset_and_length(hub, pdf_web):
    url = f"{pdf_web}/download"
    reply = hub.call("read_file", path=url, isUrl=True, offset=1, length=1)
    assert not reply.is_error, reply.text
    assert reply.text == header(url, "2 pages. Page 2 is below (offset=1). That is the end of the document.") + (
        "\n\n## Page 2\n\nSecond page: the end of the handwritten fixture."
    )


# --- read_multiple_files ---------------------------------------------------------------------------


def test_read_multiple_files_reads_pdfs_in_order_with_other_files(hub, workspace):
    notes, report, scan = workspace / "notes.txt", put_fixture(workspace, "pdf/report.pdf"), put_fixture(workspace, "pdf/scan.pdf")
    notes.write_text("one\ntwo\n")
    broken = workspace / "broken.pdf"
    broken.write_bytes(b"%PDF-1.4 nothing else")
    reply = hub.call("read_multiple_files", paths=[str(report), str(broken), str(notes), str(scan)])
    assert not reply.is_error, reply.text
    assert reply.text.startswith("Read 3 of 4 files; 1 failed.")
    assert f"--- {report} ---\n" + opening(report, "4 pages. Pages 1-4") in reply.text
    assert f"--- {broken} ---\nError: Cannot read {broken} on device test: it is not a readable PDF" in reply.text
    assert f"--- {notes} ---\n[Reading 2 lines from start" in reply.text
    assert f"--- {scan} ---\n" + opening(scan, "1 page.") in reply.text
    text = reply.text
    assert text.index(str(report)) < text.index(str(broken)) < text.index(str(notes)) < text.index(f"--- {scan}")
    assert len(images_ok(reply)) == 2
    assert total_size(reply) <= 100_000


def test_read_multiple_files_gives_each_pdf_its_share(hub, workspace):
    pages = [text_page(*(f"Page {n} line {i}: " + "words " * 12 for i in range(30))) for n in range(1, 41)]
    paths = []
    for name in ("a.pdf", "b.pdf", "c.pdf"):
        path = workspace / name
        path.write_bytes(pdf_file(pages))
        paths.append(str(path))
    reply = hub.call("read_multiple_files", paths=paths)
    assert not reply.is_error
    assert total_size(reply) <= 100_000
    assert "Truncated by the Ubique hub" not in reply.text
    for path in paths:
        assert f"--- {path} ---\n[PDF {path} on device test: 40 pages. Pages 1-" in reply.text
    assert reply.text.count("The response limit was reached; read_file with offset=") == 3
