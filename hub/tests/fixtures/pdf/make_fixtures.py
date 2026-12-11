"""Regenerate the PDF fixtures in this directory (see README.md). Not a test; run it by hand:

    cd ~/ubique-mcp/hub && uv run python tests/fixtures/pdf/make_fixtures.py

handwritten.pdf is written byte by byte below (no PDF library). ghostscript.pdf, encrypted.pdf and
restricted.pdf come from Ghostscript (gs, pdfwrite) and PostScript written below. report.pdf comes from
WeasyPrint, scan.pdf from Pillow. broken.pdf is the first half of report.pdf.
"""

import base64
import io
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def handwritten(pages: list[bytes], encoding: bytes) -> bytes:
    """A PDF 1.4 file with one Helvetica font and one uncompressed content stream per page."""
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding " + encoding + b" >>")
    pages_id = len(objects) + 1 + 2 * len(pages)
    kids = []
    for content in pages:
        stream = add(b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream")
        kids.append(
            add(
                b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 %d 0 R >> >> "
                b"/Contents %d 0 R >>" % (pages_id, font, stream)
            )
        )
    add(b"<< /Type /Pages /Kids [" + b" ".join(b"%d 0 R" % k for k in kids) + b"] /Count %d >>" % len(kids))
    catalog = add(b"<< /Type /Catalog /Pages %d 0 R >>" % pages_id)
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % number + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        out.write(b"%010d 00000 n \n" % offset)
    out.write(b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, catalog, xref))
    return out.getvalue()


HANDWRITTEN_PAGE_1 = b"""BT /F1 16 Tf 72 720 Td (Handwritten PDF fixture) Tj ET
BT /F1 11 Tf 72 690 Td [(Words)-280(spaced)-280(by)-280(kerning,)-280(not)-280(by)-280(spaces.)] TJ ET
BT /F1 11 Tf 72 672 Td (The \\200nal \\201oor plan uses the \\200 and \\201 ligature glyphs.) Tj ET
BT /F1 11 Tf 72 654 Td (This line ends with a hyphen-) Tj ET
BT /F1 11 Tf 72 640 Td (ated word that continues on the next line.) Tj ET
BT /F1 11 Tf 72 600 Td (Name) Tj 120 0 Td (Age) Tj 80 0 Td (City) Tj ET
BT /F1 11 Tf 72 584 Td (Alice) Tj 120 0 Td (31) Tj 80 0 Td (Paris) Tj ET
BT /F1 11 Tf 72 568 Td (Bob) Tj 120 0 Td (42) Tj 80 0 Td (Oslo) Tj ET
"""
HANDWRITTEN_PAGE_2 = b"BT /F1 11 Tf 72 720 Td (Second page: the end of the handwritten fixture.) Tj ET\n"
HANDWRITTEN_ENCODING = b"<< /Type /Encoding /BaseEncoding /WinAnsiEncoding /Differences [128 /fi /fl] >>"

POSTSCRIPT = b"""%!PS
/Times-Roman findfont 12 scalefont setfont
72 720 moveto (Ghostscript made this file from PostScript.) show
72 700 moveto (Item) show 220 700 moveto (Price) show
72 684 moveto (Apples) show 220 684 moveto (3.20) show
72 668 moveto (Pears) show 220 668 moveto (4.10) show
showpage
72 720 moveto (Page two of the Ghostscript file.) show
showpage
72 720 moveto (Page three of the Ghostscript file.) show
showpage
"""

REPORT_HTML = """<html><head><style>
@page {{ size: A5; margin: 1.5cm; }}
body {{ font-family: 'DejaVu Serif'; font-size: 10pt; }}
.cols {{ column-count: 2; column-gap: 1.5em; }}
table {{ border-collapse: collapse; }} td, th {{ border: 1px solid #000; padding: 2px 6px; }}
.break {{ page-break-before: always; }}
</style></head><body>
<h1>Ubique test report</h1>
<p>The official financial figures flow from the affiliate offices. Efficient staff fixed the final draft.</p>
<table><tr><th>Region</th><th>Q1</th><th>Q2</th></tr>
<tr><td>North</td><td>1,200</td><td>1,350</td></tr>
<tr><td>South</td><td>980</td><td>1,010</td></tr></table>
<p><img src="data:image/png;base64,{chart}" style="width: 6cm"></p>
<p>Figure 1: a bar chart drawn by Pillow.</p>
<div class="break cols"><p>Left column: the first topic, described in enough words that it wraps over several
lines inside the narrow column of this page.</p>
<p>Right column: the second topic, which a reader reaches after the left column has ended.</p></div>
<h2 class="break">Appendix</h2><p>The third page holds the appendix.</p>
<h2 class="break">Last page</h2><p>The fourth page ends the report.</p>
</body></html>"""


def chart_png() -> bytes:
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (360, 220), (255, 255, 255, 0))
    draw = ImageDraw.Draw(image)
    for i, height in enumerate((120, 180, 90, 150)):
        draw.rectangle((30 + i * 80, 200 - height, 80 + i * 80, 200), fill=(40 + i * 50, 90, 200 - i * 40, 255))
    draw.line((20, 200, 350, 200), fill=(0, 0, 0, 255), width=2)
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def report() -> bytes:
    import weasyprint

    chart = base64.b64encode(chart_png()).decode("ascii")
    return weasyprint.HTML(string=REPORT_HTML.format(chart=chart)).write_pdf()


def scan() -> bytes:
    """One page that is only a picture of text: no text layer."""
    from PIL import Image, ImageDraw, ImageFont

    font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 40)
    page = Image.new("L", (850, 1100), 255)
    draw = ImageDraw.Draw(page)
    draw.text((80, 120), "SCANNED INVOICE 4711", font=font, fill=0)
    draw.text((80, 220), "Total due: 99.50", font=font, fill=0)
    out = io.BytesIO()
    page.save(out, "PDF", resolution=100.0)
    return out.getvalue()


def ghostscript(postscript: bytes, *options: str) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        source, target = Path(tmp) / "in.ps", Path(tmp) / "out.pdf"
        source.write_bytes(postscript)
        subprocess.run(
            ["gs", "-q", "-dNOPAUSE", "-dBATCH", "-dSAFER", "-sDEVICE=pdfwrite", *options, f"-sOutputFile={target}", str(source)],
            check=True,
        )
        return target.read_bytes()


SECRET_PS = b"""%!PS
/Times-Roman findfont 12 scalefont setfont
72 720 moveto (This text is behind a password.) show
showpage
"""

RESTRICTED_PS = b"""%!PS
/Times-Roman findfont 12 scalefont setfont
72 720 moveto (Restricted, but readable without a password.) show
showpage
"""


def main() -> None:
    (HERE / "handwritten.pdf").write_bytes(handwritten([HANDWRITTEN_PAGE_1, HANDWRITTEN_PAGE_2], HANDWRITTEN_ENCODING))
    (HERE / "ghostscript.pdf").write_bytes(ghostscript(POSTSCRIPT))
    encrypted = ("-sOwnerPassword=owner-secret", "-sUserPassword=user-secret", "-dEncryptionR=3", "-dKeyLength=128")
    (HERE / "encrypted.pdf").write_bytes(ghostscript(SECRET_PS, *encrypted))
    restricted = ("-sOwnerPassword=owner-secret", "-dEncryptionR=3", "-dKeyLength=128", "-dPermissions=-3904")
    (HERE / "restricted.pdf").write_bytes(ghostscript(RESTRICTED_PS, *restricted))
    report_pdf = report()
    (HERE / "report.pdf").write_bytes(report_pdf)
    (HERE / "broken.pdf").write_bytes(report_pdf[: len(report_pdf) // 2])
    (HERE / "scan.pdf").write_bytes(scan())


if __name__ == "__main__":
    main()
