"""Each document library imports and does one small real operation inside the sandbox. These pin the
worker's file allowlist (lockdown_paths): a library that needs a file outside it fails here first.

The test process never imports the libraries; the image fixture is a PNG built by hand.
"""

import socket
import struct
import zlib

import pytest

from test_documents_sandbox import job, jobs_dir, leftovers  # noqa: F401  (jobs_dir is a fixture)


def png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """A solid-colour RGB PNG."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


RED = png(40, 30, (220, 20, 20))
PAGE = (
    '<html><body style="font-family: \'DejaVu Sans\'; margin: 0">'
    "<p>Hello from the sandbox</p>"
    '<img src="pic.png" style="width: 200px; height: 150px">'
    "</body></html>"
)


@pytest.fixture(scope="module")
def rendered_pdf() -> bytes:
    result = job("selftest.library_pdf", {"pic.png": RED}, {"html": PAGE})
    return result.files["out.pdf"]


def test_weasyprint_renders_html_with_a_system_font_and_a_job_directory_image(jobs_dir, rendered_pdf):
    assert rendered_pdf.startswith(b"%PDF-")
    page = job("selftest.library_pdfium", {"doc.pdf": rendered_pdf})
    assert page.data["pages"] == 1
    # 200 x 150 CSS px is 150 x 112.5 pt, and pdfium renders at 72 dpi (one pixel per point).
    assert page.data["red"] > 150 * 112 * 0.95, "the image from the job directory is on the page"
    assert page.files["page.png"].startswith(b"\x89PNG")
    assert leftovers(jobs_dir) == []


def test_pypdf_reads_the_text_and_the_embedded_system_font(jobs_dir, rendered_pdf):
    read = job("selftest.library_pypdf", {"doc.pdf": rendered_pdf}).data
    assert "Hello from the sandbox" in read["text"]
    assert any("DejaVu" in font for font in read["fonts"])


def test_weasyprint_cannot_fetch_a_remote_image(jobs_dir):
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    server.settimeout(0.3)
    try:
        url = f"http://127.0.0.1:{server.getsockname()[1]}/tracker.png"
        html = f'<p style="font-family: \'DejaVu Sans\'">Remote image below</p><img src="{url}">'
        result = job("selftest.library_pdf", {}, {"html": html})
        assert result.files["out.pdf"].startswith(b"%PDF-")
        with pytest.raises(TimeoutError):
            server.accept()
    finally:
        server.close()


def test_pillow_opens_resizes_and_saves_png_jpeg_gif_and_webp(jobs_dir):
    result = job("selftest.library_pillow", {"pic.png": RED})
    assert result.data == {
        "small.png": ["PNG", 16, 12],
        "small.jpeg": ["JPEG", 16, 12],
        "small.gif": ["GIF", 16, 12],
        "small.webp": ["WEBP", 16, 12],
    }
    assert result.files["small.jpeg"].startswith(b"\xff\xd8") and result.files["small.webp"][8:12] == b"WEBP"


def test_lxml_parses_and_serialises(jobs_dir):
    result = job("selftest.library_lxml", {"doc.xml": b"<w:doc xmlns:w='urn:x'><w:p>text</w:p></w:doc>"})
    assert result.data["tag"] == "{urn:x}doc"
    assert result.data["xml"] == '<w:doc xmlns:w="urn:x">\n  <w:p>text</w:p>\n</w:doc>\n'


def test_openpyxl_writes_and_reads_a_workbook(jobs_dir):
    result = job("selftest.library_openpyxl", params={"text": "Quarterly total"})
    assert result.data == {"A1": "Quarterly total", "B2": 42}
    assert result.files["book.xlsx"].startswith(b"PK\x03\x04")


def test_markdown_renders(jobs_dir):
    html = job("selftest.library_markdown", params={"text": "# Title\n\n| a | b |\n|---|---|\n| 1 | 2 |"}).data["html"]
    assert html.startswith("<h1>Title</h1>") and "<td>2</td>" in html
