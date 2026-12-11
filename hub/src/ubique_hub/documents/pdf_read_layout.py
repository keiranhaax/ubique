"""PDF reading, the part both processes share: which pages an offset and length name, cleaning the text
pdfium extracts, and the lines of a reply with what each costs.

The converter (pdf_read_convert.py, inside the sandbox) uses it to decide what fits in the room it was
given; the hub (pdf_read.py) uses it to write the reply. Both call the same functions with the same values,
so they agree to the character. Standard library only: the worker imports this after its lockdown.

A reply is a list of pieces, strings and images, in this order for each page:

    ## Page 3
    <the page's text>
    [the note that the text was cut]           only for a page whose text alone passes the room
    [Page 3 has no text layer ...]             a page without text: its rendering, or why it is missing
    [Page 3 is empty]                          a page with no text and nothing drawn on it
    [Page 3, image 1: ...]  <image>            each embedded image shown
    [Page 3 has 2 more images ...]             images not shown, with the reasons

Neighbouring strings are joined by a blank line, so a string costs its length plus SEPARATOR at most.
"""

from collections.abc import Mapping

MAX_SIDE = 1568
"""Longest side of an image shown, in pixels (as for image files: Claude's API refuses larger ones)."""
IMAGE_MAX_BASE64 = 75_000
"""Most base64 characters one image takes, as for image files."""
GOOD_IMAGE_BASE64 = 12_000
"""An embedded image gets at least this much while the room lasts (about 9 KB: a 400x300 photo), rather
than an even share too small to see."""
MIN_IMAGE_BASE64 = 6_000
"""Below this an embedded image is left out: it would be a thumbnail."""
MIN_RENDER_BASE64 = 20_000
"""Below this a page rendering is left out: the text on a scanned page would not be readable."""
MAX_IMAGE_PIXELS = 500_000_000
"""Images over this are not shown. pdfium decodes large images at a reduced size while drawing them (a
2,500-megapixel image costs under 100 MB), but draws nothing for one whose decoded data passes 4 GiB;
500 megapixels at 8 bytes a pixel stays below that, and above any real scan."""
TINY_PIXELS = 1024
"""Images with fewer pixels than this (32x32) are decorations: bullets, rules, spacers."""

SEPARATOR = "\n\n"
NOTE_RESERVE = 420
"""The most characters any one note line costs with its separator (checked by the tests at their
longest), kept back for a page's notes until they are written."""

ROOM, TIME, LARGE, FAILED, REPEAT, TINY = "room", "time", "large", "failed", "repeat", "tiny"
SKIP_REASONS = (ROOM, TIME, LARGE, FAILED, REPEAT, TINY)
"""Why an image was not shown: the response limit, the time limit, too many pixels, pdfium could not draw
it, the same image was shown above, a decoration."""

LIGATURES = {"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "st", "ﬆ": "st"}
DROPPED = {code: None for code in (*range(0x00, 0x09), 0x0B, 0x0C, *range(0x0E, 0x20), 0x7F, 0xFEFF, 0xFFFF)}
CLEAN = str.maketrans(LIGATURES | DROPPED)
LINE_END_HYPHEN = "￾"
"""pdfium's mark for a hyphen that ended a line; the line break itself is dropped."""


def page_range(total: int, offset: int, length: int | None) -> tuple[int, int]:
    """The pages [start, end) that offset and length name in a document of total pages. A negative offset
    names the last -offset pages (length is ignored, as for text files); an offset past the end names
    none."""
    if offset < 0:
        return max(0, total + offset), total
    end = total if length is None else min(total, offset + length)
    return offset, max(offset, end)


def clean_text(raw: str) -> str:
    """pdfium's text as markdown-friendly lines: line breaks as newlines, a hyphen that ended a line
    restored with its line break, ligature characters spelled out, control characters dropped, trailing
    spaces and runs of blank lines removed."""
    text = raw.replace("\r\n", "\n").replace("\r", "\n").replace(LINE_END_HYPHEN, "-\n").translate(CLEAN)
    lines = [line.rstrip() for line in text.split("\n")]
    kept = [line for i, line in enumerate(lines) if line or (i > 0 and lines[i - 1])]
    return "\n".join(kept).strip("\n")


def has_text(text: str) -> bool:
    """Whether text holds a letter or a digit: a page with only punctuation counts as a picture."""
    return any(character.isalnum() for character in text)


def cut_text(text: str, room: int) -> str:
    """text cut to at most room characters, at a line break when one is in the second half."""
    if len(text) <= room:
        return text
    newline = text.rfind("\n", 0, room)
    return text[:newline] if newline >= room // 2 else text[:room]


def cost(piece: str) -> int:
    """What a string piece costs in a reply, its separator included."""
    return len(piece) + len(SEPARATOR)


def base64_size(byte_count: int) -> int:
    return 4 * ((byte_count + 2) // 3)


def alone_hint(index: int) -> str:
    return f"read_file with offset={index}, length=1 shows this page alone"


# --- the lines of a page ---------------------------------------------------------------------------


def heading(index: int) -> str:
    return f"## Page {index + 1}"


def cut_line(index: int, shown: int, total: int) -> str:
    return (
        f"[The text of page {index + 1} is cut here: it has {total:,} characters and {shown:,} fit in this "
        "reply. read_file pages a PDF by whole pages, so the rest of this page cannot be read with offset and "
        "length; extract it on the device instead, with a program run through start_process.]"
    )


def render_line(index: int, width: int, height: int) -> str:
    return (
        f"[Page {index + 1} has no text layer (a scan or a drawing), so it is shown as an image, rendered at "
        f"{width}x{height} pixels]"
    )


def render_missing_line(index: int, reason: str, *, alone: bool, width: int = 0, height: int = 0) -> str:
    return f"[Page {index + 1} has no text layer (a scan or a drawing), and its image is not shown: {render_reason(index, reason, alone, width, height)}]"


def render_reason(index: int, reason: str, alone: bool, width: int, height: int) -> str:
    if reason == LARGE:
        return f"it holds an image of {width:,}x{height:,} pixels, over the {MAX_IMAGE_PIXELS // 1_000_000:,}-megapixel limit"
    if reason == FAILED:
        return "pdfium could not render it"
    limit = "response" if reason == ROOM else "time"
    return f"the {limit} limit was reached" + ("" if alone else f" ({alone_hint(index)})")


def empty_line(index: int) -> str:
    return f"[Page {index + 1} is empty]"


def image_line(index: int, number: int, width: int, height: int, shown_width: int, shown_height: int) -> str:
    size = f"{width:,}x{height:,} pixels"
    if (shown_width, shown_height) == (width, height):
        return f"[Page {index + 1}, image {number}: {size}]"
    return f"[Page {index + 1}, image {number}: {size}, shown at {shown_width}x{shown_height}]"


def skipped_line(index: int, skipped: Mapping[str, int], *, alone: bool) -> str:
    """The note for the images of a page that are not shown, or "" when there are none."""
    total = sum(skipped.get(reason, 0) for reason in SKIP_REASONS)
    if not total:
        return ""
    parts = ", ".join(skip_part(reason, skipped[reason]) for reason in SKIP_REASONS if skipped.get(reason))
    noun = "image" if total == 1 else "images"
    return f"[Page {index + 1} has {total:,} more {noun} not shown: {parts}{skip_hint(index, skipped, alone)}]"


def skip_hint(index: int, skipped: Mapping[str, int], alone: bool) -> str:
    """How to see the images left out at a limit: read the page alone, unless it already is."""
    if alone or not (skipped.get(ROOM) or skipped.get(TIME)):
        return ""
    return f" ({alone_hint(index)})"


SKIP_WORDS = {
    ROOM: "left out at the response limit",
    TIME: "left out at the time limit",
    LARGE: f"over the {MAX_IMAGE_PIXELS // 1_000_000:,}-megapixel limit",
    FAILED: "that pdfium could not draw",
    REPEAT: "the same as an image shown above",
    TINY: "too small to matter (fewer pixels than 32x32)",
}


def skip_part(reason: str, count: int) -> str:
    return f"{count:,} {SKIP_WORDS[reason]}"
