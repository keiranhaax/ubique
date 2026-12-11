"""write_pdf's replies, hub side: the converter's result checked (it comes from a worker that parsed
content and images from outside, so nothing in it is trusted until it checks out), then the message for
Claude. Pure functions.

The image sources a first job asks for are loaded through the device with the caller's authority, so the
hub loads only sources the caller wrote. A converter finds a source in an <img> of the markdown, and the
hub, which parses no document, checks it against the caller's text as written: each source must appear in
it where markdown or HTML puts an image source (after "(", "<" or "]:" of markdown, after "=" or a quote
of an attribute, and before a space, ")", ">" or a quote), in one of the forms a source takes on its way
to the converter (forms). A worker asking for anything else gets the call refused before anything loads.
The check is lexical: a link target the caller wrote passes as well as an image, a word in prose does not.
"""

import html
import itertools
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from ubique_hub.documents.pdf_write_args import PAGE_FORMATS
from ubique_hub.documents.types import Converted, SandboxError

BAD_RESULT = "The PDF converter returned an invalid result; nothing was written."
OUTPUT = "out.pdf"
MAX_ITEMS = 1000
"""Most missing images or font names a result may list."""
MAX_TEXT = 8192
"""Longest source, reason or font name a result may hold."""
MAX_NEEDS = 100
"""Most sources a first job asks for, all distinct (pdf_write_convert.MAX_NEEDS)."""
MAX_SOURCE = 4096
"""Longest source a first job asks for (pdf_write_convert.MAX_SOURCE)."""
URL_SPACE = " \t\n\f\r"
"""What the converter strips from both ends of a source (pdf_write_convert.WHITESPACE)."""
URL_DROPPED = "\t\n\r"
"""What it drops inside one (pdf_write_convert.TAB_OR_NEWLINE)."""
MARKDOWN_ESCAPES = "\\`*_{}[]()>#+-.!|"
"""The characters Python-Markdown's backslash escapes (its ESCAPED_CHARS with write_pdf's extensions)."""
TAB_LENGTH = 4
INTRODUCED = re.compile(r"(?:[(<\"'=]|\]:)[ \t\n\r\f]*\Z")
"""What comes before an image source: "(" or "<" of a markdown image, "]:" of a reference definition, "=" or
a quote of an HTML attribute, then perhaps spaces (at most MAX_GAP characters in all)."""
MAX_GAP = 64
AFTER = r"(?=[ \t\n\r\f)>\"'])"
"""What comes after one: a space or a line's end, ")" or ">" of a markdown image, the attribute's quote."""
MAX_OCCURRENCES = 1000
"""Places a source is looked at in one form of a text before it counts as not written there. It bounds the
hub's time (a source the caller wrote comes up long before), so a worker asking for sources that are not
there costs about a second on the largest markdown."""
DROPPED = str.maketrans("", "", URL_DROPPED)
ESCAPED = re.compile(r"\\([" + re.escape(MARKDOWN_ESCAPES) + r"])")
BLANK_LINE = re.compile(r"(?<=\n) +\n")
SHOWN_SOURCE = 300
SHOWN_DATA_URL = 60
"""Characters of an image source shown in a reply: a path or URL in full unless it is very long, a data:
URL (which can be a megabyte) only its start."""
SHOWN_MISSING = 40
"""Images not loaded that a reply lists before it counts the rest."""
SHOWN_RUNS = 60
"""Page-order runs shown before the rest is summed up."""
FONTS_NOTE = (
    "The PDF uses the hub's own fonts in their place (the DejaVu and Liberation families; Liberation Sans, "
    "Serif and Mono stand in for Arial, Times New Roman and Courier New)."
)


@dataclass(frozen=True)
class Result:
    pdf: bytes
    pages: int
    size: tuple[float, float]
    """The first page, in points (create only)."""
    missing: list[tuple[str, str]]
    fonts: list[str]
    original_pages: int = 0
    order: tuple[tuple[int, int], ...] = ()


def needs(converted: Converted, written: Sequence[str]) -> list[str] | None:
    """The image sources a first job asks the hub to load, or None when it rendered already. Each must be
    one a converter can have found in written, the markdown the caller wrote for this call; else nothing
    is loaded (BAD_RESULT)."""
    data = converted.data
    if not isinstance(data, dict) or "needs" not in data:
        return None
    sources = data["needs"]
    if set(data) != {"needs"} or converted.files or not requested(sources) or unwritten(sources, written):
        raise SandboxError(BAD_RESULT)
    return sources


def requested(sources: Any) -> bool:
    """1 to MAX_NEEDS distinct sources, each as the converter passes one on."""
    if not (isinstance(sources, list) and 0 < len(sources) <= MAX_NEEDS):
        return False
    return all(type(src) is str and passed_on(src) for src in sources) and len(set(sources)) == len(sources)


def passed_on(src: str) -> bool:
    """Cleaned as the converter cleans a URL attribute, not a data: URL (the renderer reads those itself) and
    not over MAX_SOURCE characters."""
    cleaned = src == src.strip(URL_SPACE) and not any(character in src for character in URL_DROPPED)
    return cleaned and 0 < len(src) <= MAX_SOURCE and src[:5].lower() != "data:"


# --- sources the caller wrote ----------------------------------------------------------------------------


def unwritten(sources: Sequence[str], written: Sequence[str]) -> list[str]:
    """The sources that appear in none of the written texts, in none of their forms, where an image source
    goes."""
    left = list(sources)
    for form in itertools.chain.from_iterable(map(forms, written)):
        left = [src for src in left if not names(form, src)]
        if not left:
            break
    return left


def names(form: str, src: str) -> bool:
    """Whether src appears in form where an image source goes. The source itself is searched for (a literal,
    which the regex engine finds fast), then what comes before it."""
    places = itertools.islice(re.finditer(re.escape(src) + AFTER, form), MAX_OCCURRENCES)
    return any(INTRODUCED.search(form, max(0, place.start() - MAX_GAP), place.start()) for place in places)


def forms(text: str) -> Iterator[str]:
    """text as a source written in it may reach the converter: as Python-Markdown cleans it up first, with
    HTML entities decoded (in an attribute or a markdown URL), with markdown's backslash escapes undone (in a
    markdown URL), with both, and with tabs and newlines dropped, as they are inside a URL attribute."""
    base = markdown_text(text)
    decoded = html.unescape(base)
    yield base
    yield decoded
    unescaped = ESCAPED.sub(r"\1", base)
    yield unescaped
    yield html.unescape(unescaped)
    yield joined(base)
    yield joined(decoded)


def markdown_text(text: str) -> str:
    """text as Python-Markdown reads it (its NormalizeWhitespace step), between newlines."""
    text = text.replace("\x02", "").replace("\x03", "").replace("\r\n", "\n").replace("\r", "\n")
    return "\n" + BLANK_LINE.sub("\n", text.expandtabs(TAB_LENGTH)) + "\n"


def joined(text: str) -> str:
    return "\n" + text.translate(DROPPED) + "\n"


def created(converted: Converted) -> Result:
    data = checked(converted, {"pages", "size", "missing", "fonts"})
    size = data["size"]
    if not (isinstance(size, list) and len(size) == 2 and all(type(side) in (int, float) and side > 0 for side in size)):
        raise SandboxError(BAD_RESULT)
    return Result(pdf_file(converted), data["pages"], (float(size[0]), float(size[1])), pairs(data["missing"]), data["fonts"])


def modified(converted: Converted, operations: int) -> Result:
    data = checked(converted, {"pages", "original_pages", "order", "missing", "fonts"})
    order, original = data["order"], data["original_pages"]
    if not (whole(original) and isinstance(order, list) and len(order) == data["pages"]):
        raise SandboxError(BAD_RESULT)
    runs = tuple(page_source(item, original, operations) for item in order)
    pdf = pdf_file(converted)
    return Result(pdf, data["pages"], (0.0, 0.0), pairs(data["missing"]), data["fonts"], original, runs)


def checked(converted: Converted, keys: set[str]) -> dict[str, Any]:
    data = converted.data
    if not isinstance(data, dict) or set(data) != keys or not whole(data["pages"]) or not texts(data["fonts"]):
        raise SandboxError(BAD_RESULT)
    return data


def pdf_file(converted: Converted) -> bytes:
    pdf = converted.files.get(OUTPUT)
    if set(converted.files) != {OUTPUT} or not isinstance(pdf, bytes) or not pdf.startswith(b"%PDF-"):
        raise SandboxError(BAD_RESULT)
    return pdf


def whole(value: Any) -> bool:
    return type(value) is int and value > 0


def texts(value: Any) -> bool:
    return isinstance(value, list) and len(value) <= MAX_ITEMS and all(type(v) is str and len(v) <= MAX_TEXT for v in value)


def pairs(value: Any) -> list[tuple[str, str]]:
    if not isinstance(value, list) or len(value) > MAX_ITEMS or not all(isinstance(v, list) and len(v) == 2 and texts(v) for v in value):
        raise SandboxError(BAD_RESULT)
    return [(src, reason) for src, reason in value]


def page_source(item: Any, original: int, operations: int) -> tuple[int, int]:
    """One entry of the page order: (-1, page of the original) or (insert operation, its page)."""
    if not (isinstance(item, list) and len(item) == 2 and all(type(v) is int for v in item)):
        raise SandboxError(BAD_RESULT)
    source, page = item
    if not (-1 <= source < operations and page >= 0 and (source >= 0 or page < original)):
        raise SandboxError(BAD_RESULT)
    return source, page


# --- messages ------------------------------------------------------------------------------------------


def created_message(target: str, device: str, size: int, result: Result, missing: list[tuple[str, str]],
                    *, replaced: bool, unused_path: str | None) -> str:
    pages = f"{result.pages} page" + ("" if result.pages == 1 else "s")
    lines = [f"Created {target} on device {device}: {pages}, {size:,} bytes, first page {page_size(result.size)}."]
    if replaced:
        lines.append("Replaced the file that was there.")
    if unused_path:
        lines.append(f"path ({unused_path}) was not used: with markdown content, the PDF goes to outputPath.")
    return "\n".join(lines + notes(missing, result.fonts))


def modified_message(target: str, source: str, device: str, size: int, result: Result,
                     missing: list[tuple[str, str]]) -> str:
    head = (
        f"Wrote {target} on device {device}: {result.pages} pages, {size:,} bytes, from {source} "
        f"({result.original_pages} pages), which is unchanged."
    )
    return "\n".join([head, f"Page order, 0-based: {page_order(result.order)}."] + notes(missing, result.fonts))


def notes(missing: list[tuple[str, str]], fonts: Sequence[str]) -> list[str]:
    lines = []
    if missing:
        lines.append("Images not loaded (they are left out of the PDF):")
        lines += [f"- {shown(src)}: {reason}" for src, reason in missing[:SHOWN_MISSING]]
        if len(missing) > SHOWN_MISSING:
            lines.append(f"- and {len(missing) - SHOWN_MISSING} more not listed here.")
    if fonts:
        lines.append(f"Fonts not installed on the hub: {', '.join(fonts)}. {FONTS_NOTE}")
    return lines


def shown(src: str) -> str:
    limit = SHOWN_DATA_URL if src[:5].lower() == "data:" else SHOWN_SOURCE
    return src if len(src) <= limit else src[: limit - 3] + "..."


def page_size(size: tuple[float, float]) -> str:
    width, height = size
    for name, (w, h) in PAGE_FORMATS.items():
        if abs(width - w) < 1 and abs(height - h) < 1:
            return f"{name} {'portrait' if w < h else 'landscape'}"
        if abs(width - h) < 1 and abs(height - w) < 1:
            return f"{name} {'landscape' if w < h else 'portrait'}"
    return f"{width:.0f} x {height:.0f} pt"


def page_order(order: Sequence[tuple[int, int]]) -> str:
    """Runs of consecutive pages from one source: "0-1: original pages 0-1; 2: content[1] page 0"."""
    runs: list[list[int]] = []
    for position, (source, page) in enumerate(order):
        if runs and runs[-1][1] == source and runs[-1][3] == page - 1:
            runs[-1][3] = page
        else:
            runs.append([position, source, page, page])
    shown_runs = [describe_run(run) for run in runs[:SHOWN_RUNS]]
    if len(runs) > SHOWN_RUNS:
        shown_runs.append(f"and {len(runs) - SHOWN_RUNS} more runs")
    return "; ".join(shown_runs)


def describe_run(run: list[int]) -> str:
    start, source, first, last = run
    count = last - first
    where = f"{start}" if count == 0 else f"{start}-{start + count}"
    name = "original" if source < 0 else f"content[{source}]"
    pages = f"page {first}" if count == 0 else f"pages {first}-{last}"
    return f"{where}: {name} {pages}"
