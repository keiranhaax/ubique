"""write_pdf's arguments, checked in the hub before any I/O: which mode, where the PDF goes, the page
options and the operations. Pure functions; every problem is a ToolInputError that says what to change.

The rules write_pdf keeps (its description in tools/reference.json says the same):

- content is a string: CREATE a PDF from that markdown. It goes to outputPath, or to path when outputPath
  is omitted, and that name must end in .pdf (so a markdown or text file passed as path is never
  overwritten with a PDF). An existing file is never replaced, unless the caller names it as both path
  and outputPath: that is the one way to ask for a file to be replaced, and the refusal says so. When
  outputPath names another file than path, path is not used, and the reply says that.
- content is a list: MODIFY the PDF at path into a new file. outputPath is required, must end in .pdf,
  must differ from path and must not exist yet; the original is never changed.
- Operations run in order, each on the document the operations before it left: a later operation's
  indexes count the pages an earlier insert added and not the ones an earlier delete removed. Within one
  delete, every index refers to the document before that delete (duplicates count once). An insert puts
  its pages before pageIndex; pageIndex equal to the page count appends.
- options (both modes) and an insert's pdfOptions take format, landscape and margin, nothing else; an
  insert's pdfOptions override options key by key. They shape pages rendered from markdown only.
"""

import posixpath
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ubique_hub.errors import ToolInputError
from ubique_hub.files_common import whole_number

MAX_MARKDOWN_CHARS = 2_000_000
"""Markdown characters one call renders, all inserts together: about 600 pages of plain text, which
WeasyPrint lays out well inside the 60 s budget."""
MAX_OPERATIONS = 100

PAGE_FORMATS: dict[str, tuple[float, float]] = {
    "A3": (841.89, 1190.55),
    "A4": (595.28, 841.89),
    "A5": (419.53, 595.28),
    "A6": (297.64, 419.53),
    "Letter": (612.0, 792.0),
    "Legal": (612.0, 1008.0),
    "Tabloid": (792.0, 1224.0),
    "Ledger": (1224.0, 792.0),
}
"""Page sizes in points (width, height), as Puppeteer names them (Ledger is Tabloid turned)."""

POINTS_PER_UNIT = {"mm": 72 / 25.4, "cm": 72 / 2.54, "in": 72.0, "pt": 1.0, "px": 0.75, "pc": 12.0}
LENGTH = re.compile(r"\s*(\d+(?:\.\d+)?|\.\d+)\s*([a-z]*)\s*", re.IGNORECASE)
DEFAULT_MARGIN = round(20 * POINTS_PER_UNIT["mm"], 3)
"""20 mm on every side."""
MAX_MARGIN = 720.0
"""10 inches: no margin is that wide on a page that keeps room for content."""

OPTION_KEYS = ("format", "landscape", "margin")
SIDES = ("top", "right", "bottom", "left")
SUPPORTED = (
    f"format ({', '.join(list(PAGE_FORMATS)[:-1])} or Ledger), landscape (true or false) and margin (one CSS "
    'length for every side, such as "20mm", "1in" or "36pt", or an object with top, right, bottom and left)'
)

NOT_PDF = (
    "write_pdf writes PDF files, so {which} must end in .pdf ({name!r} does not). content holds the markdown "
    "itself; to change an existing PDF, pass a list of operations as content and the PDF as path."
)
NEEDS_OUTPUT = (
    "Modifying a PDF needs outputPath, a new .pdf file for the result: write_pdf keeps the original at path "
    "unchanged. Pass outputPath, for example {example!r}."
)
SAME_OUTPUT = (
    "outputPath must differ from path: write_pdf keeps the original PDF unchanged and writes the result to a "
    "new file. Choose another outputPath, for example {example!r}."
)


@dataclass(frozen=True)
class PageOptions:
    """options or pdfOptions, checked. None: not given (the default applies)."""

    format: str | None = None
    landscape: bool | None = None
    margin: tuple[float, float, float, float] | None = None

    def merged(self, override: "PageOptions") -> "PageOptions":
        """These options with every key override gives replacing this one's."""
        landscape = self.landscape if override.landscape is None else override.landscape
        return PageOptions(override.format or self.format, landscape, override.margin or self.margin)

    def params(self) -> dict[str, Any]:
        """For the converter: size in points or None (the converter's default), landscape, margins."""
        size = PAGE_FORMATS[self.format] if self.format else None
        margin = self.margin or (DEFAULT_MARGIN,) * 4
        return {"size": list(size) if size else None, "landscape": self.landscape, "margin": list(margin)}


@dataclass(frozen=True)
class Create:
    target: str
    replace: bool
    """The caller named target as both path and outputPath: an existing file there may be replaced."""
    unused_path: str | None
    """path, when outputPath names another file."""
    markdown: str
    page: PageOptions


@dataclass(frozen=True)
class Delete:
    pages: tuple[int, ...]
    """Sorted, without duplicates."""


@dataclass(frozen=True)
class Insert:
    at: int
    markdown: str | None
    source: str | None
    """sourcePdfPath."""
    page: PageOptions
    """options with this insert's pdfOptions on top."""


@dataclass(frozen=True)
class Modify:
    source: str
    target: str
    operations: tuple[Delete | Insert, ...]


def parse(arguments: Mapping[str, Any]) -> Create | Modify:
    """write_pdf's arguments (validated against the schema) as a request, or a ToolInputError."""
    page = page_options(arguments.get("options"), "options")
    content = arguments["content"]
    if isinstance(content, str):
        return create_request(arguments, content, page)
    return modify_request(arguments, content, page)


def create_request(arguments: Mapping[str, Any], markdown: str, page: PageOptions) -> Create:
    path, output = arguments["path"], arguments.get("outputPath")
    target = path if output is None else output
    check_pdf_name(target, "path" if output is None else "outputPath")
    check_markdown_size(len(markdown), "content")
    replace = output is not None and same_path(output, path)
    unused = path if output is not None and not replace else None
    return Create(target, replace, unused, markdown, page)


def modify_request(arguments: Mapping[str, Any], content: Sequence[Mapping[str, Any]], page: PageOptions) -> Modify:
    path, output = arguments["path"], arguments.get("outputPath")
    if output is None:
        raise ToolInputError(NEEDS_OUTPUT.format(example=numbered(path)))
    check_pdf_name(output, "outputPath")
    if same_path(output, path):
        raise ToolInputError(SAME_OUTPUT.format(example=numbered(path)))
    if not content:
        raise ToolInputError("content is an empty list of operations; give at least one delete or insert.")
    if len(content) > MAX_OPERATIONS:
        raise ToolInputError(f"content has {len(content)} operations; write_pdf takes at most {MAX_OPERATIONS} per call.")
    operations = tuple(operation(f"content[{i}]", raw, page) for i, raw in enumerate(content))
    check_markdown_size(sum(len(op.markdown or "") for op in operations if isinstance(op, Insert)), "the markdown in content")
    return Modify(path, output, operations)


def operation(where: str, raw: Mapping[str, Any], page: PageOptions) -> Delete | Insert:
    if raw["type"] == "delete":
        pages = sorted({whole_number(f"{where}.pageIndexes", value, minimum=0) for value in raw["pageIndexes"]})
        if not pages:
            raise ToolInputError(f"{where} (delete) lists no pages in pageIndexes.")
        return Delete(tuple(pages))
    return insert(where, raw, page)


def insert(where: str, raw: Mapping[str, Any], page: PageOptions) -> Insert:
    at = whole_number(f"{where}.pageIndex", raw["pageIndex"], minimum=0)
    markdown, source = raw.get("markdown"), raw.get("sourcePdfPath")
    if (markdown is None) == (source is None):
        raise ToolInputError(
            f"{where} (insert) needs exactly one of markdown (the pages to render) or sourcePdfPath (a PDF on the "
            "device to copy every page from)."
        )
    if source is not None and "pdfOptions" in raw:
        raise ToolInputError(
            f"{where}.pdfOptions applies to pages rendered from markdown; this insert copies the pages of "
            "sourcePdfPath as they are."
        )
    return Insert(at, markdown, source, page.merged(page_options(raw.get("pdfOptions"), f"{where}.pdfOptions")))


# --- page options --------------------------------------------------------------------------------------


def page_options(raw: Mapping[str, Any] | None, name: str) -> PageOptions:
    if raw is None:
        return PageOptions()
    unknown = sorted(set(raw) - set(OPTION_KEYS))
    if unknown:
        keys = "a key" if len(unknown) == 1 else "keys"
        raise ToolInputError(
            f"{name} has {keys} write_pdf does not use: {', '.join(unknown)}. Ubique supports {SUPPORTED}. "
            "Anything else about the page's look goes in the markdown, as HTML and CSS."
        )
    return PageOptions(page_format(raw.get("format"), name), landscape(raw.get("landscape"), name), margins(raw.get("margin"), name))


def page_format(value: Any, name: str) -> str | None:
    if value is None:
        return None
    found = {key.lower(): key for key in PAGE_FORMATS}.get(value.lower()) if isinstance(value, str) else None
    if found is None:
        raise ToolInputError(f"{name}.format must be one of {', '.join(PAGE_FORMATS)}, not {value!r}.")
    return found


def landscape(value: Any, name: str) -> bool | None:
    if value is None or isinstance(value, bool):
        return value
    raise ToolInputError(f"{name}.landscape must be true or false, not {value!r}.")


def margins(value: Any, name: str) -> tuple[float, float, float, float] | None:
    """One length for every side, or {top, right, bottom, left} with the default for a side left out."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        side = length(value, f"{name}.margin")
        return (side, side, side, side)
    unknown = sorted(set(value) - set(SIDES))
    if unknown:
        raise ToolInputError(f"{name}.margin takes top, right, bottom and left, not {', '.join(unknown)}.")
    top, right, bottom, left = (length(value[s], f"{name}.margin.{s}") if s in value else DEFAULT_MARGIN for s in SIDES)
    return (top, right, bottom, left)


def length(value: Any, where: str) -> float:
    """A CSS length in points: a number with mm, cm, in, pt, px or pc, or zero."""
    points = css_points(value)
    if points is None:
        raise ToolInputError(
            f'{where} must be a CSS length with a unit (mm, cm, in, pt, px or pc), such as "20mm", not {value!r}.'
        )
    if points > MAX_MARGIN:
        raise ToolInputError(f"{where} is {value!r}, more than 10 inches.")
    return round(points, 3)


def css_points(value: Any) -> float | None:
    """value in points, or None when it is not a length. A unit is required, except for zero."""
    if type(value) in (int, float):
        return 0.0 if value == 0 else None
    found = LENGTH.fullmatch(value) if isinstance(value, str) else None
    if found is None:
        return None
    number, unit = float(found[1]), found[2].lower()
    if not unit:
        return 0.0 if number == 0 else None
    return number * POINTS_PER_UNIT[unit] if unit in POINTS_PER_UNIT else None


# --- names ---------------------------------------------------------------------------------------------


def check_pdf_name(name: str, which: str) -> None:
    if posixpath.splitext(name)[1].lower() != ".pdf":
        raise ToolInputError(NOT_PDF.format(which=which, name=name))


def check_markdown_size(size: int, what: str) -> None:
    if size > MAX_MARKDOWN_CHARS:
        raise ToolInputError(
            f"{what} has {size:,} characters; write_pdf renders at most {MAX_MARKDOWN_CHARS:,} per call. "
            "Split the document: create it from its first part, then add the rest with insert operations."
        )


def same_path(a: str, b: str) -> bool:
    return posixpath.normpath(a) == posixpath.normpath(b)


def numbered(path: str) -> str:
    """path with _2 before its suffix: a name to suggest for a new file."""
    root, suffix = posixpath.splitext(path)
    return f"{root}_2{suffix or '.pdf'}"
