"""PDF reading: the reply, written from a checked result (pdf_read_result) with the lines of
pdf_read_layout. The header comes first:

    [PDF /a/report.pdf on device vps: 12 pages. Pages 1-3 are below (offset=0, 3 pages). The response limit
    was reached; read_file with offset=3 continues. 2 images shown, 1 left out at the response or time limit
    (each page's notes say how to see them).]

then each page as pdf_read_layout describes it. Neighbouring text is one text block; images stand between.
"""

import base64

import mcp_types as t

from ubique_hub.budget import ContentBlock, block_size
from ubique_hub.documents import pdf_read_layout as layout
from ubique_hub.documents.pdf_read_result import PageRead, PdfRead, Picture, bad
from ubique_hub.files_multi import merge

HEADER_RESERVE = 420
"""The most characters the header takes besides the file's name and the device id (checked by the tests
with every number at its longest)."""

LEFT_OUT = (layout.ROOM, layout.TIME)


def header_room(name: str, device: str) -> int:
    return HEADER_RESERVE + len(name) + len(device) + len(layout.SEPARATOR)


def plural(count: int, noun: str) -> str:
    return f"{count:,} {noun}" if count == 1 else f"{count:,} {noun}s"


def blocks(result: PdfRead, name: str, device: str, limit: int) -> list[ContentBlock]:
    """The reply's blocks; a result that does not fit in limit characters is refused (the converter
    planned it to fit, so it did not do what it was asked)."""
    alone = len(result.sections) == 1
    pieces: list[str | ContentBlock] = [header(result, name, device)]
    for section in result.sections:
        pieces.extend(section_pieces(section, alone))
    reply = merge(pieces)
    if sum(block_size(block) for block in reply) > limit:
        raise bad()
    return reply


def header(result: PdfRead, name: str, device: str) -> str:
    head = f"[PDF {name} on device {device}: {plural(result.total, 'page')}."
    if not result.sections:
        last = result.total - 1
        return (
            f"{head} Offset {result.start} is past the last page (offset {last}). Use an offset from 0 to {last}, "
            "or a negative offset such as -1 for the last page.]"
        )
    return f"{head} {where(result)} {following(result)}{images_note(result)}]"


def where(result: PdfRead) -> str:
    first, count = result.start, len(result.sections)
    if count == 1:
        return f"Page {first + 1} is below (offset={first})."
    return f"Pages {first + 1}-{first + count} are below (offset={first}, {count:,} pages)."


def following(result: PdfRead) -> str:
    after = result.start + len(result.sections)
    if after >= result.total:
        return "That is the end of the document."
    if result.stopped in LEFT_OUT:
        limit = "response" if result.stopped == layout.ROOM else "time"
        return f"The {limit} limit was reached; read_file with offset={after} continues."
    rest = result.total - after
    verb = "follows" if rest == 1 else "follow"
    return f"{plural(rest, 'more page')} {verb}: read_file with offset={after} continues."


def images_note(result: PdfRead) -> str:
    shown = sum(len(s.images) + bool(s.render and s.render.picture) for s in result.sections)
    left = sum(left_out(section) for section in result.sections)
    if not shown and not left:
        return ""
    note = f" {plural(shown, 'image')} shown"
    if left:
        note += f", {left:,} left out at the response or time limit (each page's notes say how to see them)"
    return note + "."


def left_out(section: PageRead) -> int:
    rendered = int(section.render is not None and section.render.status in LEFT_OUT)
    return rendered + sum(section.skipped.get(reason, 0) for reason in LEFT_OUT)


def section_pieces(section: PageRead, alone: bool) -> list[str | ContentBlock]:
    index = section.index
    pieces: list[str | ContentBlock] = [layout.heading(index)]
    if section.text:
        pieces.append(section.text)
    if section.cut:
        pieces.append(layout.cut_line(index, *section.cut))
    if section.kind == "empty":
        pieces.append(layout.empty_line(index))
    pieces.extend(render_pieces(section, alone))
    for image in section.images:
        line = layout.image_line(index, image.number, image.width, image.height, image.shown_width, image.shown_height)
        pieces.extend([line, image_block(image.picture)])
    skipped = layout.skipped_line(index, section.skipped, alone=alone)
    return pieces + ([skipped] if skipped else [])


def render_pieces(section: PageRead, alone: bool) -> list[str | ContentBlock]:
    render = section.render
    if render is None:
        return []
    if render.picture is None:
        line = layout.render_missing_line(section.index, render.status, alone=alone, width=render.width, height=render.height)
        return [line]
    return [layout.render_line(section.index, render.width, render.height), image_block(render.picture)]


def image_block(picture: Picture) -> t.ImageContent:
    return t.ImageContent(type="image", data=base64.b64encode(picture.data).decode("ascii"), mime_type=picture.mime_type)
