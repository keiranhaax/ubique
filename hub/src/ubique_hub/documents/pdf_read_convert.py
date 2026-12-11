"""The PDF reader. It runs only inside the sandbox worker, which is why it imports pypdfium2 (and Pillow,
through images_convert) at the top: the hub process never imports it (pdf_read.py calls it by name through
sandbox.run_job).

read_pages(inputs={"pdf": bytes}, params={"offset", "length", "room", "time_s"}) reads the pages that offset
and length name (pdf_read_layout.page_range) in two passes, and returns what fits in room characters:

1. Text, page by page, with pdfium: content-stream order, which is reading order for what browsers, office
   suites, LaTeX and Ghostscript write; pdfium spells out ligature glyphs and marks hyphens that end a
   line. The pass stops before a page that would not fit (the first page is cut instead) and, after half
   of time_s, before any further page. It also notes each page's images (pixel size only, nothing decoded)
   and whether a page without text has anything drawn on it.
2. Images, in page order, in the room the text left: a page without text is rendered whole; on other pages
   each embedded image is drawn by pdfium at no more than MAX_SIDE pixels (pdfium decodes large images at a
   reduced size, so memory stays low) and encoded with images_convert.fit. An image shown earlier in the
   reply is not shown again; decorations (fewer pixels than 32x32), images over MAX_IMAGE_PIXELS and images
   whose size pdfium cannot read are counted, not drawn. Each image gets an even share of what is left, at
   least GOOD_IMAGE_BASE64 while that lasts.

Text comes from pdfium alone. pypdf gave the same reading order on the fixtures, about 20 times slower, and
left ligatures as U+FB01 and friends; its layout mode fixes tables drawn column by column but interleaves
the lines of two-column text. See the doc-pdf-read report.
"""

import hashlib
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from PIL import Image

from ubique_hub.documents import images_convert
from ubique_hub.documents import pdf_read_layout as layout
from ubique_hub.documents.types import ConversionError, Converted

TEXT_SHARE = 0.5
"""The text pass starts no page after this share of time_s, so the images get the rest."""
MAX_RENDER_SCALE = 4.0
"""A small page is rendered at most 4 pixels per point (288 dpi)."""

PASSWORD = (
    "it is protected by a password, and the hub does not take PDF passwords. Remove the password on the device "
    "first (for example with qpdf --password=PASSWORD --decrypt in.pdf out.pdf, if qpdf is installed) and read "
    "the copy."
)
OPEN_ERRORS = {
    pdfium_c.FPDF_ERR_PASSWORD: PASSWORD,
    pdfium_c.FPDF_ERR_SECURITY: "it is encrypted with a security handler pdfium does not support.",
}
NOT_A_PDF = "it is not a readable PDF: the file is damaged, cut short or not a PDF."
NO_PAGES = "it has no pages."


class Undrawable(Exception):
    """pdfium could not draw an image or a page."""


@dataclass
class Section:
    """One page of the reply, as the two passes build it."""

    index: int
    text: str
    kind: str
    """"text", "picture" (no text, something drawn: rendered whole) or "empty"."""
    sizes: list[tuple[int, int]]
    """Pixel size of each image on the page, in pdfium's object order; (0, 0) when unknown."""
    cut: list[int] | None = None
    render: dict[str, Any] | None = None
    images: list[dict[str, Any]] = field(default_factory=list)
    skipped: dict[str, int] = field(default_factory=dict)

    @property
    def reserve(self) -> int:
        """Room kept back for this page's note line until pass 2 writes it."""
        return layout.NOTE_RESERVE if self.kind != "text" or self.sizes else 0

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1

    def report(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "text": self.text,
            "kind": self.kind,
            "cut": self.cut,
            "render": self.render,
            "images": self.images,
            "skipped": self.skipped,
        }


@dataclass
class Reply:
    """What the converter is building: the room left, the image files, the clock."""

    room: int
    deadline: float
    clock: Callable[[], float]
    alone: bool = False
    files: dict[str, bytes] = field(default_factory=dict)
    seen: set[tuple[str, int, int]] = field(default_factory=set)
    candidates: int = 0

    def late(self) -> bool:
        return self.clock() > self.deadline


def read_pages(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    clock = time.monotonic
    started, time_s = clock(), float(params["time_s"])
    document = open_document(inputs["pdf"])
    total = len(document)
    length = params["length"]
    start, end = layout.page_range(total, int(params["offset"]), None if length is None else int(length))
    reply = Reply(int(params["room"]), started + time_s * TEXT_SHARE, clock)
    sections, stopped = read_texts(document, start, end, reply)
    reply.deadline, reply.alone = started + time_s, len(sections) == 1
    reply.candidates = sum(candidate_count(section) for section in sections)
    for section in sections:
        show_images(document, section, reply)
    data = {"total": total, "start": start, "stopped": stopped, "sections": [s.report() for s in sections]}
    return Converted(data=data, files=reply.files)


def open_document(data: bytes) -> pdfium.PdfDocument:
    try:
        return pdfium.PdfDocument(data)
    except pdfium.PdfiumError:
        raise ConversionError(open_error(data)) from None


def open_error(data: bytes) -> str:
    """Why pdfium cannot open data. The error code pypdfium2 reports can be stale (pdfium keeps its last
    error across a successful load, which is how a file without pages fails), so data is loaded once more
    here: if that load succeeds, the file has no pages; if not, its error is fresh."""
    raw = pdfium_c.FPDF_LoadMemDocument64(data, len(data), None)
    if raw:
        pdfium_c.FPDF_CloseDocument(raw)
        return NO_PAGES
    return OPEN_ERRORS.get(pdfium_c.FPDF_GetLastError(), NOT_A_PDF)


# --- pass 1: text --------------------------------------------------------------------------------


def read_texts(document: pdfium.PdfDocument, start: int, end: int, reply: Reply) -> tuple[list[Section], str]:
    """The sections that fit, and why the pass stopped: "end", "length", "room" or "time"."""
    sections: list[Section] = []
    for index in range(start, end):
        if sections and reply.late():
            return sections, "time"
        section = survey(document, index)
        if section_cost(section) > reply.room:
            return overflow(sections, section, reply, end, len(document))
        reply.room -= section_cost(section)
        sections.append(section)
    return sections, stop_reason(end, end, len(document))


def overflow(sections: list[Section], section: Section, reply: Reply, end: int, total: int) -> tuple[list[Section], str]:
    """The pass's result when section does not fit: the pages before it, or, when it is the first, the page
    with its text cut."""
    if sections:
        return sections, "room"
    return [cut_section(section, reply)], stop_reason(section.index + 1, end, total)


def stop_reason(after: int, end: int, total: int) -> str:
    """Why the pass ended before page after, when after is past the room ("room") or the pages asked for."""
    if after < end:
        return "room"
    return "end" if end == total else "length"


def survey(document: pdfium.PdfDocument, index: int) -> Section:
    """A page's text, its images' pixel sizes and its kind; nothing is decoded or drawn."""
    page = document[index]
    textpage = page.get_textpage()
    try:
        text = layout.clean_text(textpage.get_text_range())
        sizes = [pixel_size(image) for image in page_images(page)]
        drawn = pdfium_c.FPDFPage_CountObjects(page) > 0
    finally:
        textpage.close()
        page.close()
    kind = "text" if layout.has_text(text) else ("picture" if drawn else "empty")
    return Section(index, text if kind == "text" else "", kind, sizes)


def page_images(page: pdfium.PdfPage) -> Iterator[pdfium.PdfImage]:
    return page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE])


def pixel_size(image: pdfium.PdfImage) -> tuple[int, int]:
    try:
        return image.get_px_size()
    except pdfium.PdfiumError:
        return (0, 0)


def section_cost(section: Section) -> int:
    text = layout.cost(section.text) if section.text else 0
    return layout.cost(layout.heading(section.index)) + text + section.reserve


def cut_section(section: Section, reply: Reply) -> Section:
    """The first page, whose text alone passes the room: its text cut so the page and its notes fit."""
    fixed = layout.cost(layout.heading(section.index)) + section.reserve + layout.NOTE_RESERVE
    shown = layout.cut_text(section.text, max(0, reply.room - fixed - len(layout.SEPARATOR)))
    section.cut, section.text = [len(shown), len(section.text)], shown
    reply.room -= section_cost(section) + layout.cost(layout.cut_line(section.index, *section.cut))
    return section


# --- pass 2: images --------------------------------------------------------------------------------


def candidate_count(section: Section) -> int:
    """Images pass 2 may draw for this page: its rendering, or its images that are neither tiny nor large."""
    if section.kind == "picture":
        return 1
    return sum(1 for size in section.sizes if size_reason(size) is None)


def size_reason(size: tuple[int, int]) -> str | None:
    """Why an image is not drawn, judged by its pixel size alone: pdfium could not read the size, too many
    pixels, a decoration; None when it may be drawn."""
    pixels = size[0] * size[1]
    if pixels == 0:
        return layout.FAILED
    if pixels > layout.MAX_IMAGE_PIXELS:
        return layout.LARGE
    return layout.TINY if pixels < layout.TINY_PIXELS else None


def show_images(document: pdfium.PdfDocument, section: Section, reply: Reply) -> None:
    """Pass 2 for one page: its note's reserve given back, its images shown or counted, their lines paid."""
    reply.room += section.reserve
    if section.kind == "empty":
        reply.room -= layout.cost(layout.empty_line(section.index))
    elif section.kind == "picture":
        show_render(document, section, reply)
    elif section.sizes:
        show_embedded(document, section, reply)
        reply.room -= layout.cost(layout.skipped_line(section.index, section.skipped, alone=reply.alone)) if section.skipped else 0


def show_render(document: pdfium.PdfDocument, section: Section, reply: Reply) -> None:
    """The rendering of a page without text, or the reason it is missing, with its line's cost paid."""
    reply.candidates -= 1
    status, size = render_status(section, reply)
    if status is None:
        status, size = try_render(document, section, reply)
    if status != "shown":
        section.render = {"status": status, "file": "", "width": size[0], "height": size[1]}
        reply.room -= layout.cost(layout.render_missing_line(section.index, status, alone=reply.alone, width=size[0], height=size[1]))


def render_status(section: Section, reply: Reply) -> tuple[str | None, tuple[int, int]]:
    """Why the page cannot be rendered before trying (an image over the limit, no room, no time), or None."""
    large = largest(section.sizes)
    if large[0] * large[1] > layout.MAX_IMAGE_PIXELS:
        return layout.LARGE, large
    if render_room(section, reply) < layout.MIN_RENDER_BASE64:
        return layout.ROOM, (0, 0)
    return (layout.TIME, (0, 0)) if reply.late() else (None, (0, 0))


def largest(sizes: list[tuple[int, int]]) -> tuple[int, int]:
    return max(sizes, key=lambda size: size[0] * size[1], default=(0, 0))


def render_room(section: Section, reply: Reply) -> int:
    line = layout.cost(layout.render_line(section.index, layout.MAX_SIDE, layout.MAX_SIDE))
    return min(layout.IMAGE_MAX_BASE64, reply.room - line)


def try_render(document: pdfium.PdfDocument, section: Section, reply: Reply) -> tuple[str, tuple[int, int]]:
    page = document[section.index]
    try:
        encoded, size = encode(render_page(page), render_room(section, reply))
    except Undrawable:
        return layout.FAILED, (0, 0)
    except ConversionError:
        return layout.ROOM, (0, 0)
    finally:
        page.close()
    name = f"p{section.index}-render"
    reply.files[name] = encoded
    section.render = {"status": "shown", "file": name, "width": size[0], "height": size[1]}
    reply.room -= layout.cost(layout.render_line(section.index, *size)) + layout.base64_size(len(encoded))
    return "shown", size


def render_page(page: pdfium.PdfPage) -> Image.Image:
    width, height = page.get_size()
    if min(width, height) <= 0:
        raise Undrawable
    scale = min(layout.MAX_SIDE / max(width, height), MAX_RENDER_SCALE)
    try:
        return page.render(scale=scale).to_pil()
    except pdfium.PdfiumError:
        raise Undrawable from None


def show_embedded(document: pdfium.PdfDocument, section: Section, reply: Reply) -> None:
    """Each image of a text page shown or counted as skipped. The page is loaded again only when it has an
    image to draw and there is time left; otherwise the sizes pass 1 noted are enough to count them."""
    if not candidate_count(section) or reply.late():
        count_undrawn(section, reply)
        return
    page = document[section.index]
    try:
        for number, (image, size) in enumerate(zip(page_images(page), section.sizes), 1):
            reason = size_reason(size)
            if reason is None:
                reply.candidates -= 1
                reason = show_image(image, number, size, section, reply)
            if reason:
                section.skip(reason)
    finally:
        page.close()


def count_undrawn(section: Section, reply: Reply) -> None:
    """Count a page's images without drawing any: decorations and large ones by size, the rest as out of time."""
    for size in section.sizes:
        section.skip(size_reason(size) or layout.TIME)
    reply.candidates -= candidate_count(section)


def show_image(image: pdfium.PdfImage, number: int, size: tuple[int, int], section: Section, reply: Reply) -> str | None:
    """Show one embedded image; the reason it was skipped, or None when it was shown."""
    key, share = image_key(image, size), image_share(section, number, size, reply)
    reason = skip_reason(key, share, reply)
    if reason:
        return reason
    try:
        encoded, shown = encode(draw_image(image, size), share)
    except Undrawable:
        return layout.FAILED
    except ConversionError:
        return layout.ROOM
    add_image(section, number, size, shown, encoded, reply)
    if key:
        reply.seen.add(key)
    return None


def skip_reason(key: tuple[str, int, int] | None, share: int, reply: Reply) -> str | None:
    """Why an image is not drawn at all: shown above already, no time left, or too little room."""
    if key in reply.seen:
        return layout.REPEAT
    if reply.late():
        return layout.TIME
    return layout.ROOM if share < layout.MIN_IMAGE_BASE64 else None


def image_share(section: Section, number: int, size: tuple[int, int], reply: Reply) -> int:
    """The base64 characters this image may take: an even share of the room (keeping its line and the
    page's note), at least GOOD_IMAGE_BASE64 while it lasts, at most IMAGE_MAX_BASE64."""
    line = layout.cost(layout.image_line(section.index, number, *size, layout.MAX_SIDE + 1, layout.MAX_SIDE + 1))
    room = reply.room - line - layout.NOTE_RESERVE
    even = room // max(1, reply.candidates + 1)
    return min(layout.IMAGE_MAX_BASE64, room, max(even, layout.GOOD_IMAGE_BASE64))


def image_key(image: pdfium.PdfImage, size: tuple[int, int]) -> tuple[str, int, int] | None:
    """What makes two image objects the same image: their stream's bytes and size (None if unreadable)."""
    try:
        return hashlib.sha256(bytes(image.get_data(decode_simple=False))).hexdigest(), *size
    except pdfium.PdfiumError:
        return None


def add_image(section: Section, number: int, size: tuple[int, int], shown: tuple[int, int], encoded: bytes, reply: Reply) -> None:
    name = f"p{section.index}-{number}"
    reply.files[name] = encoded
    section.images.append(
        {"number": number, "file": name, "width": size[0], "height": size[1], "shown_width": shown[0], "shown_height": shown[1]}
    )
    line = layout.image_line(section.index, number, *size, *shown)
    reply.room -= layout.cost(line) + layout.base64_size(len(encoded))


def draw_image(image: pdfium.PdfImage, size: tuple[int, int]) -> Image.Image:
    """The image as it appears on the page (masks and rotation applied), drawn by pdfium at its own
    resolution or MAX_SIDE on its longer side, whichever is smaller."""
    left, bottom, right, top = image.get_bounds()
    width, height = abs(right - left), abs(top - bottom)
    if min(width, height) < 1:
        raise Undrawable
    pixels_w, pixels_h = size if (size[0] < size[1]) == (width < height) else (size[1], size[0])
    scale = min(max(pixels_w / width, pixels_h / height), layout.MAX_SIDE / max(width, height))
    matrix = image.get_matrix()
    image.set_matrix(matrix.scale(scale, scale))
    try:
        return image.get_bitmap(render=True, scale_to_original=False).to_pil()
    except pdfium.PdfiumError:
        raise Undrawable from None
    finally:
        image.set_matrix(matrix)


def encode(image: Image.Image, base64_room: int) -> tuple[bytes, tuple[int, int]]:
    """image as JPEG (WebP when it has transparency) of at most base64_room base64 characters and
    MAX_SIDE pixels a side; ConversionError when it cannot be made that small."""
    if image.mode == "RGBA" and image.getextrema()[3] == (255, 255):
        image = image.convert("RGB")
    elif image.mode not in ("RGB", "RGBA"):
        image = image.convert("RGB")
    if max(image.size) > layout.MAX_SIDE:
        image = images_convert.prepare(image, layout.MAX_SIDE)
    encoded, _, size = images_convert.fit(image, base64_room // 4 * 3)
    return encoded, size
