"""write_pdf's modify mode, worker side: a copy of a PDF with pages deleted and inserted (pypdf). Runs only
inside the sandbox worker; the hub process never imports this module.

modify_pdf(inputs={"original.pdf", "source-K.pdf", "markdown-I.md", "image-N", ...},
           params={"operations": [...], "assets": None or {source: "image-N" or None}})

Each operation, in order, on the document the operations before it left:
    {"type": "delete", "pages": [sorted indexes]}
    {"type": "insert", "at": index, "markdown": "markdown-I.md", "page": {"size", "landscape", "margin"}}
    {"type": "insert", "at": index, "pdf": "source-K.pdf"}
Pages rendered from markdown take the original's first page size unless the page names one. Images in
that markdown take two jobs, exactly as in pdf_write_convert.create_pdf.

The copy starts as a clone of the original (its metadata, outline and forms stay). Encrypted PDFs are
refused: write_pdf does not remove a document's protection. Error messages name the type of a pypdf
failure, never its text, which can quote the file.

The result: data {"pages", "original_pages", "order" ([source, page] for every page of the result:
source -1 for the original, else the index of the insert operation), "missing", "fonts"} and "out.pdf".

inspect_pdf reads a PDF back (pages, sizes, text, images): how the tests check write_pdf's output inside
the sandbox.
"""

import io
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from pypdf import PdfReader, PdfWriter
from pypdf.errors import PyPdfError

from ubique_hub.documents import pdf_write_convert as convert
from ubique_hub.documents.types import ConversionError, Converted

ORIGINAL = "original.pdf"
ORIGINAL_SOURCE = -1
PDF_ERRORS = (PyPdfError, ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError, OSError, AssertionError)
"""What pypdf raises on a damaged file."""
MAX_SIDE = 14400.0
"""The largest page side PDF readers handle (200 inches); a bigger original falls back to A4 for new pages."""
ENCRYPTED = (
    "is encrypted, and write_pdf does not change encrypted PDFs. Decrypt it on the device first, for example "
    "with qpdf --decrypt, then modify the decrypted copy."
)


@dataclass
class Edit:
    """The document being built, and where each of its pages came from."""

    writer: PdfWriter
    order: list[list[int]]
    missing: dict[str, str] = field(default_factory=dict)
    fonts: dict[str, None] = field(default_factory=dict)

    def delete(self, where: str, pages: list[int]) -> None:
        count = len(self.order)
        beyond = [page for page in pages if page >= count]
        if beyond:
            raise ConversionError(
                f"{where} (delete): page {beyond[0]} does not exist; the document has {count} pages at that point "
                f"(0 to {count - 1})."
            )
        if len(pages) >= count:
            raise ConversionError(f"{where} (delete) would remove every page; a PDF needs at least one.")
        for page in sorted(pages, reverse=True):
            self.writer.remove_page(page)
            del self.order[page]

    def insert(self, where: str, at: int, reader: PdfReader, source: int) -> None:
        count = len(self.order)
        if at > count:
            raise ConversionError(
                f"{where} (insert): pageIndex {at} is past the end; the document has {count} pages at that point, "
                f"so pageIndex can be 0 to {count}."
            )
        try:
            for offset, page in enumerate(reader.pages):
                self.writer.insert_page(page, at + offset)
                self.order.insert(at + offset, [source, offset])
        except PDF_ERRORS as e:
            raise ConversionError(f"{where} (insert): its pages could not be copied ({type(e).__name__}).") from None

    def note(self, rendered: convert.Rendered) -> None:
        self.missing.update({src: reason for src, reason in rendered.missing})
        self.fonts.update(dict.fromkeys(rendered.fonts))


def modify_pdf(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    operations = params["operations"]
    bodies = {i: convert.markdown_body(inputs[op["markdown"]].decode("utf-8")) for i, op in enumerate(operations) if "markdown" in op}
    needs = convert.image_sources(bodies.values()) if params["assets"] is None else []
    if needs:
        return Converted({"needs": needs})
    original = open_pdf(inputs[ORIGINAL], "it")
    edit = Edit(clone(original), [[ORIGINAL_SOURCE, page] for page in range(len(original.pages))])
    fallback = first_page_size(original)
    for index, operation in enumerate(operations):
        apply(edit, index, operation, Sources(inputs, params["assets"] or {}, bodies, fallback))
    data = {
        "pages": len(edit.order),
        "original_pages": len(original.pages),
        "order": edit.order,
        "missing": [[src, reason] for src, reason in edit.missing.items()],
        "fonts": list(edit.fonts),
    }
    return Converted(data, {convert.OUTPUT: pdf_bytes(edit.writer)})


@dataclass(frozen=True)
class Sources:
    """What insert operations draw their pages from."""

    inputs: Mapping[str, bytes]
    assets: Mapping[str, str | None]
    bodies: Mapping[int, convert.Body]
    fallback: tuple[float, float]


def apply(edit: Edit, index: int, operation: Mapping[str, Any], sources: Sources) -> None:
    where = f"content[{index}]"
    if operation["type"] == "delete":
        edit.delete(where, operation["pages"])
    elif "pdf" in operation:
        edit.insert(where, operation["at"], open_pdf(sources.inputs[operation["pdf"]], f"{where} (insert): its sourcePdfPath"), index)
    else:
        page = convert.page_box(operation["page"], sources.fallback)
        rendered = convert.render(convert.html_document(sources.bodies[index].html, page), sources.inputs, sources.assets)
        edit.note(rendered)
        edit.insert(where, operation["at"], open_pdf(rendered.pdf, f"{where} (insert): its rendered markdown"), index)


def open_pdf(data: bytes, label: str) -> PdfReader:
    """A readable, unencrypted PDF with at least one page; label names it in errors ("it", "content[2] ...")."""
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise ConversionError(f"{label} {ENCRYPTED}")
        count = len(reader.pages)
    except PDF_ERRORS as e:
        raise ConversionError(f"{label} is not a readable PDF ({type(e).__name__}).") from None
    if count == 0:
        raise ConversionError(f"{label} has no pages.")
    return reader


def clone(reader: PdfReader) -> PdfWriter:
    try:
        return PdfWriter(clone_from=reader)
    except PDF_ERRORS as e:
        raise ConversionError(f"it is not a readable PDF ({type(e).__name__}).") from None


def first_page_size(reader: PdfReader) -> tuple[float, float]:
    """The first page's size as shown (rotation applied), in points; A4 when it is missing or absurd."""
    try:
        page = reader.pages[0]
        width, height = abs(float(page.mediabox.width)), abs(float(page.mediabox.height))
        turned = int(page.rotation) % 180 == 90
    except PDF_ERRORS:
        return convert.DEFAULT_SIZE
    size = (height, width) if turned else (width, height)
    return size if all(convert.MIN_CONTENT <= side <= MAX_SIDE for side in size) else convert.DEFAULT_SIZE


def pdf_bytes(writer: PdfWriter) -> bytes:
    out = io.BytesIO()
    try:
        writer.write(out)
    except PDF_ERRORS as e:
        raise ConversionError(f"the result could not be written ({type(e).__name__}).") from None
    return out.getvalue()


def inspect_pdf(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """Every page of inputs["doc.pdf"]: its text (pypdf), its size in points and the pixel size of each image
    it draws (pdfium's page objects, so an image shared in the resources counts only where it is drawn)."""
    import pypdfium2
    import pypdfium2.raw as pdfium_c

    reader = open_pdf(inputs["doc.pdf"], "it")
    drawn = pypdfium2.PdfDocument(inputs["doc.pdf"])
    pages = [
        {
            "text": page.extract_text(),
            "size": [float(page.mediabox.width), float(page.mediabox.height)],
            "images": [list(o.get_px_size()) for o in drawn[i].get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE])],
        }
        for i, page in enumerate(reader.pages)
    ]
    return Converted({"pages": pages})
