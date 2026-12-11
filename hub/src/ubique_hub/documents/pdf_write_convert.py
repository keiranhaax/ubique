"""write_pdf, worker side: markdown to HTML to PDF with WeasyPrint. Runs only inside the sandbox worker
(pdf_write.py calls it by name through sandbox.run_job); the hub process never imports this module.

create_pdf(inputs={"content.md": UTF-8 markdown, "image-N": bytes, ...},
           params={"page": {"size", "landscape", "margin"}, "assets": None or {source: "image-N" or None}})

Images take two jobs. In the first ("assets" is None) the markdown is converted and its <img> sources are
found by the rules of the HTML parser WeasyPrint uses (scan_body); if any names a source other than a data:
URL, the job returns {"needs": [sources]} without rendering, and the hub loads those sources from the
device (only those the caller's markdown names: pdf_write_reply.needs). The second job gets their bytes as
inputs and "assets" mapping each source to its input (None: not loaded). A document without such images
renders in the first job.

Before rendering, every <img src> is rewritten: a loaded image to "ubique-asset:<input name>", a data: URL
kept when it is at most MAX_DATA_URL characters and holds an image, anything else removed (the alt text
shows instead, and the result lists it under "missing"). The
URL fetcher (job_fetcher) serves only ubique-asset: inputs and those data: URLs and refuses every other
URL: http, https, file, ftp, other schemes, and so whatever a stylesheet, @import, url(), <link>, <object>,
<embed> or an SVG <image> asks for. The sandbox has no network and no files outside the job directory
anyway; the fetcher makes the refusal deliberate and quiet.

Images, data: URLs included, are checked before WeasyPrint sees them: PNG, JPEG, GIF, WebP or SVG by their
bytes, rasters at most MAX_PIXELS (Pillow's own decompression-bomb limit is set to the same number for the
render).

The result: data {"pages", "size" (first page, points), "missing" ([source, reason] for images the
worker left out), "fonts" (font families the document asks for that fontconfig does not have)} and the
file "out.pdf".
"""

import contextlib
import io
import itertools
import re
import warnings
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.error import URLError
from urllib.request import DataHandler, Request

import markdown
from tinyhtml5.constants import namespaces, table_insert_mode_elements
from tinyhtml5.parser import HTMLParser
from tinyhtml5.treebuilder import TreeBuilder

from ubique_hub.documents.types import ConversionError, Converted

MARKDOWN = "content.md"
OUTPUT = "out.pdf"
ASSET_SCHEME = "ubique-asset"
MAX_DATA_URL = 1 << 20
"""Characters of a data: URL the renderer decodes (about 750 KB of image)."""
MAX_SOURCE = 4096
"""Longest image source the hub is asked to load; longer ones (other than data: URLs) are left out."""
MAX_REPORTED = 300
"""Characters of a source the result quotes."""
MAX_NEEDS = 100
"""Distinct image sources a first job asks for; the hub loads at most 20 of them and reports the rest."""
MAX_MISSING = 200
"""Images left out that a result lists, so a result always passes the hub's check (pdf_write_reply)."""
MAX_FONTS = 20
MAX_FONT_NAME = 100
"""Missing font families a result lists, and the characters of each it quotes."""
TOO_MANY = "write_pdf loads at most 20 images per call"
"""The hub's reason for the images past its limit (pdf_write_assets.TOO_MANY), for those past MAX_NEEDS."""
MAX_PIXELS = 50_000_000
DEFAULT_SIZE = (595.28, 841.89)
"""A4 portrait, in points: the page size when options name none."""
MIN_CONTENT = 72.0
"""Points of width and height the margins must leave for content."""
POINTS_PER_PX = 0.75

EXTENSIONS = ["extra", "sane_lists"]
"""Tables, fenced code, footnotes, attribute lists, definition lists, abbreviations, markdown in HTML."""
WHITESPACE = " \t\n\f\r"
TAB_OR_NEWLINE = "\t\n\r"
"""How WeasyPrint cleans a URL attribute (html.parse_url), so sources match what it would request."""

NESTED = "the document is nested too deeply to {what}; flatten its lists, quotes or HTML elements."
MAX_DEPTH = 500
"""Levels of elements below <body> a document may have, checked by scan_body before the renderer parses it.
WeasyPrint itself gives up much sooner (about 160 levels of blocks or lists, 320 of inline elements), and
quickly, with RecursionError. The limit is for the HTML parser (tinyhtml5, used by WeasyPrint), whose time
grows with the square of the depth: 20,000 levels take over 20 s per parse."""
TOO_DEEP = NESTED.format(what=f"lay out (more than {MAX_DEPTH} levels of elements)")
BODY_START = "<!DOCTYPE html>\n<html><head></head><body>\n"
BODY_END = "\n</body></html>"
"""What html_document writes around a body: scan_body reads a body in the parser state the render reads it in
(no quirks, in body), up to the same end (whose newline reopens formatting elements left open)."""
NOT_AN_IMAGE = "it is not a PNG, JPEG, GIF, WebP or SVG image"
NOT_A_DATA_URL = "it is not a data: URL the renderer can read"
TOO_MANY_PIXELS = f"it has more than {MAX_PIXELS // 1_000_000} megapixels"
DECODE_ERRORS = (OSError, SyntaxError, ValueError, EOFError, TypeError, IndexError, KeyError)
RASTERS = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)
FONT_FAMILY = re.compile(r"font-family\s*:\s*([^;{}]+)", re.IGNORECASE)
GENERIC_FAMILIES = frozenset({
    "serif", "sans-serif", "monospace", "cursive", "fantasy", "system-ui", "ui-serif", "ui-sans-serif",
    "ui-monospace", "ui-rounded", "math", "emoji", "fangsong", "inherit", "initial", "unset", "revert",
})

STYLE = """
html { font-family: "DejaVu Sans", "Liberation Sans", sans-serif; font-size: 11pt; line-height: 1.45; color: #111; }
h1, h2, h3, h4, h5, h6 { line-height: 1.2; margin: 1em 0 0.45em; break-after: avoid; }
h1 { font-size: 1.9em; } h2 { font-size: 1.5em; } h3 { font-size: 1.25em; } h4 { font-size: 1.1em; }
p, ul, ol, dl, table, pre, blockquote, figure { margin: 0 0 0.8em; }
code, kbd, samp, pre { font-family: "DejaVu Sans Mono", "Liberation Mono", monospace; font-size: 0.9em; }
code { background: #f3f3f3; padding: 0 0.2em; border-radius: 2px; }
pre { background: #f3f3f3; border: 1px solid #ddd; padding: 0.6em 0.8em; white-space: pre-wrap; overflow-wrap: anywhere; }
pre code { background: none; padding: 0; font-size: 1em; }
table { border-collapse: collapse; }
th, td { border: 1px solid #bbb; padding: 0.3em 0.6em; text-align: left; vertical-align: top; }
th { background: #eee; }
blockquote { border-left: 3px solid #ccc; padding-left: 0.8em; color: #444; }
img, svg { max-width: 100%; }
hr { border: 0; border-top: 1px solid #ccc; }
"""


@dataclass(frozen=True)
class Page:
    width: float
    height: float
    margin: tuple[float, float, float, float]
    """top, right, bottom, left, in points."""

    def css(self) -> str:
        t, r, b, left = self.margin
        return f"@page {{ size: {self.width:.2f}pt {self.height:.2f}pt; margin: {t:.2f}pt {r:.2f}pt {b:.2f}pt {left:.2f}pt; }}"


@dataclass(frozen=True)
class AssetFiles:
    """The images the hub loaded for this job, checked: served by name, or rejected with a reason."""

    mapping: Mapping[str, str | None]
    served: Mapping[str, tuple[bytes, str]]
    """input name -> (bytes, media type)."""
    rejected: Mapping[str, str]

    def resolve(self, src: str) -> tuple[str | None, str]:
        """What an <img src> becomes (None: removed) and why it was left out ("" when the hub said why)."""
        if src[:5].lower() == "data:":
            return data_source(src)
        if len(src) > MAX_SOURCE:
            return None, f"its address is longer than {MAX_SOURCE:,} characters"
        name = self.mapping.get(src, "")
        if not name:
            return None, "" if src in self.mapping else TOO_MANY
        if name in self.rejected:
            return None, self.rejected[name]
        return f"{ASSET_SCHEME}:{name}", ""


@dataclass(frozen=True)
class Rendered:
    pdf: bytes
    pages: int
    size: tuple[float, float]
    missing: list[list[str]]
    fonts: list[str]

    def facts(self) -> dict[str, Any]:
        return {"pages": self.pages, "size": list(self.size), "missing": self.missing, "fonts": self.fonts}


def create_pdf(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    body = markdown_body(inputs[MARKDOWN].decode("utf-8"))
    needs = image_sources([body]) if params["assets"] is None else []
    if needs:
        return Converted({"needs": needs})
    page = page_box(params["page"], DEFAULT_SIZE)
    rendered = render(html_document(body.html, page), inputs, params["assets"] or {})
    return Converted(rendered.facts(), {OUTPUT: rendered.pdf})


# --- markdown and HTML -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Body:
    """A document's body: its HTML and the source of each <img> in it, cleaned, in the order they come."""

    html: str
    images: tuple[str, ...]


def markdown_body(text: str) -> Body:
    """The HTML body for markdown text, at most MAX_DEPTH levels deep, and its images. Raw HTML passes
    through; inline SVG counts as a block."""
    converter = markdown.Markdown(extensions=EXTENSIONS)
    converter.block_level_elements.append("svg")
    try:
        html = converter.convert(text)
    except RecursionError:
        raise ConversionError(NESTED.format(what="convert")) from None
    return html_body(html)


def html_body(html: str) -> Body:
    """An HTML body, checked by scan_body, with its images."""
    return Body(html, scan_body(html).images)


@dataclass(frozen=True)
class Scanned:
    depth: int
    """The most levels of elements below <body> in the tree the parser builds."""
    images: tuple[str, ...]


def scan_body(html: str, limit: int = MAX_DEPTH) -> Scanned:
    """What the HTML parser makes of a body placed as html_document places it, text left out: how deep its
    elements nest and the source of each <img>. ConversionError (TOO_DEEP) when the tree is more than limit
    levels deep below <body>, and as soon as the parser's stack is, so a deeper document costs only its first
    limit levels."""
    scan = DepthScan(limit)
    try:
        scan.parse(BODY_START + html + BODY_END)
    except TooDeep:
        raise ConversionError(TOO_DEEP) from None
    depth = scan.tree.depth()
    if depth > limit:
        raise ConversionError(TOO_DEEP)
    return Scanned(depth, tuple(scan.tree.images))


class TooDeep(Exception):
    pass


COMMENT = "#comment"
"""A comment's name in the depth scan (no tag name starts with #)."""


class Stub:
    """An element as the depth scan keeps it: what tinyhtml5's rules read (name, namespace, attributes, parent,
    whether it has content) and its children, without text. Children are kept as tinyhtml5's etree builder
    keeps them, quirks included: `children` is the list its own methods walk (append_child adds to it,
    insert_before does not), `elements` the element tree the renderer gets."""

    __slots__ = ("name", "namespace", "name_tuple", "attributes", "parent", "children", "elements", "filled")

    def __init__(self, name: str, namespace: str | None, attributes: Mapping[Any, str]) -> None:
        self.name = name
        self.namespace = namespace
        self.name_tuple = (namespaces["html"] if namespace is None else namespace, name)
        self.attributes = dict(attributes)
        self.parent: Stub | None = None
        self.children: list[Stub] = []
        self.elements: list[Stub] = []
        self.filled = False

    def has_content(self) -> bool:
        return self.filled or bool(self.elements)

    def append_child(self, node: "Stub") -> None:
        self.children.append(node)
        self.elements.append(node)
        node.parent = self

    def insert_before(self, node: "Stub", reference: "Stub") -> None:
        self.elements.insert(self.elements.index(reference), node)
        node.parent = self

    def remove_child(self, node: "Stub") -> None:
        self.children.remove(node)
        self.elements.remove(node)
        node.parent = None

    def insert_text(self, data: str, insert_before: "Stub | None" = None) -> None:
        self.filled = self.filled or not self.elements

    def reparent_children(self, parent: "Stub") -> None:
        """As tinyhtml5 does it: the children it lists move, and every child (an element inserted with
        insert_before too) leaves this element's tree."""
        parent.filled = parent.filled or (self.filled and not parent.children)
        for child in self.children:
            parent.append_child(child)
        self.children, self.elements, self.filled = [], [], False

    def clone(self) -> "Stub":
        return Stub(self.name, self.namespace, self.attributes)


class Skeleton(TreeBuilder):
    """tinyhtml5's tree builder with Stubs for elements. The parser's rules run as they do for WeasyPrint, on the
    same stack of open elements, list of active formatting elements and element tree, but nothing keeps text.
    It stops as soon as the stack holds more than limit levels below <body>: the parser's time grows with the
    stack's depth. The tree can be deeper than the stack ever was (the adoption agency moves elements, an end
    tag can take an element from the middle of the stack), so depth() measures the tree itself. It also records
    the source of each HTML <img> as it is inserted, cleaned as WeasyPrint cleans it."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.images: list[str] = []
        super().__init__(namespace_html_elements=False)

    def reset(self) -> None:
        super().reset()
        self.document = Stub("#document", None, {})

    def create_element(self, token: Mapping[str, Any]) -> Stub:
        return Stub(token["name"], token.get("namespace", self.default_namespace), token["data"])

    def insert_doctype(self, token: Mapping[str, Any]) -> None:
        pass

    def insert_comment(self, token: Mapping[str, Any], parent: Stub) -> None:
        parent.append_child(Stub(COMMENT, None, {}))

    def get_document(self, full_tree: bool = False) -> None:
        return None

    def insert_element_normal(self, token: Mapping[str, Any]) -> Stub:
        element = self.create_element(token)
        self.open_elements[-1].append_child(element)
        return self.opened(element)

    def insert_element_table(self, token: Mapping[str, Any]) -> Stub:
        """In a table, an element that is not part of it goes before the table (foster parenting)."""
        if self.open_elements[-1].name not in table_insert_mode_elements:
            return self.insert_element_normal(token)
        element = self.create_element(token)
        parent, before = self.get_table_misnested_node_position()
        if before is None:
            parent.append_child(element)
        else:
            parent.insert_before(element, before)
        return self.opened(element)

    def opened(self, element: Stub) -> Stub:
        self.open_elements.append(element)
        if len(self.open_elements) - 2 > self.limit:
            raise TooDeep
        if element.name == "img" and element.namespace is None:
            self.images.append(clean_url(element.attributes.get("src")))
        return element

    def depth(self) -> int:
        """The most levels of elements below <body> in the tree (the document is level -2, <html> -1). The walk
        empties every element's lists as it goes: parent and child links make the tree a cycle, which would
        otherwise stay in memory until a full garbage collection."""
        deepest, pending = 0, [(self.document, -2)]
        while pending:
            node, level = pending.pop()
            deepest = max(deepest, level)
            pending.extend((child, level + 1) for child in node.elements if child.name != COMMENT)
            node.children, node.elements = [], []
        return deepest


class DepthScan(HTMLParser):
    """tinyhtml5's parser (the tokenizer and every insertion mode) on a Skeleton. Parse errors are not kept."""

    def __init__(self, limit: int) -> None:
        super().__init__(namespace_html_elements=False)
        self.tree = Skeleton(limit)
        self.phases = {name: type(phase)(self, self.tree) for name, phase in self.phases.items()}

    def parse_error(self, errorcode: str, datavars: Any = None) -> None:
        pass


def html_document(body: str, page: Page) -> str:
    """A whole HTML document: the default style and page box first, so the document's own CSS wins. The body
    starts as BODY_START's does and ends with BODY_END."""
    head = f'<!DOCTYPE html>\n<html><head><meta charset="utf-8"><style>{STYLE}\n{page.css()}</style></head>'
    return f"{head}<body>\n{body}{BODY_END}"


def image_sources(bodies: Iterable[Body]) -> list[str]:
    """The <img> sources in the bodies the hub should load: once each, in order, data: URLs and over-long
    addresses aside, at most MAX_NEEDS."""
    wanted = dict.fromkeys(src for body in bodies for src in body.images if loadable(src))
    return list(itertools.islice(wanted, MAX_NEEDS))


def loadable(src: str) -> bool:
    return bool(src) and src[:5].lower() != "data:" and len(src) <= MAX_SOURCE


def clean_url(value: str | None) -> str:
    """A URL attribute cleaned the way WeasyPrint cleans it before resolving it."""
    text = (value or "").strip(WHITESPACE)
    for character in TAB_OR_NEWLINE:
        text = text.replace(character, "")
    return text


# --- the page ----------------------------------------------------------------------------------------


def page_box(spec: Mapping[str, Any], fallback: tuple[float, float]) -> Page:
    """The page from options: size (or fallback), turned for landscape, with margins that leave room."""
    width, height = oriented(spec["size"] or fallback, spec["landscape"])
    margin = tuple(float(side) for side in spec["margin"])
    top, right, bottom, left = margin
    if width - left - right < MIN_CONTENT or height - top - bottom < MIN_CONTENT:
        raise ConversionError(
            f"the margins leave less than 1 inch for content on a {width:.0f} x {height:.0f} pt page; use smaller margins."
        )
    return Page(width, height, (top, right, bottom, left))


def oriented(size: Iterable[float], landscape: bool | None) -> tuple[float, float]:
    width, height = (float(side) for side in size)
    if landscape is None or (width > height) == landscape:
        return width, height
    return height, width


# --- rendering ---------------------------------------------------------------------------------------


def render(html: str, inputs: Mapping[str, bytes], mapping: Mapping[str, str | None]) -> Rendered:
    """html as a PDF, its images served from inputs as mapping says, nothing fetched from anywhere else."""
    with image_limits():
        files = asset_files(inputs, mapping)
        from weasyprint import HTML

        try:
            document = HTML(string=html, url_fetcher=job_fetcher(files.served), base_url=None)
            missing = link_images(document.etree_element, files)
            requested = requested_fonts(document.etree_element)
            laid_out = document.render()
            pdf = laid_out.write_pdf()
        except RecursionError:
            raise ConversionError(NESTED.format(what="lay out")) from None
    first = laid_out.pages[0]
    size = (round(first.width * POINTS_PER_PX, 2), round(first.height * POINTS_PER_PX, 2))
    return Rendered(pdf, len(laid_out.pages), size, missing, missing_fonts(requested))


@contextlib.contextmanager
def image_limits() -> Iterator[None]:
    """Pillow refuses images over MAX_PIXELS while this lasts (its warning becomes an error)."""
    from PIL import Image

    saved = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            yield
    finally:
        Image.MAX_IMAGE_PIXELS = saved


def asset_files(inputs: Mapping[str, bytes], mapping: Mapping[str, str | None]) -> AssetFiles:
    served: dict[str, tuple[bytes, str]] = {}
    rejected: dict[str, str] = {}
    for name in dict.fromkeys(n for n in mapping.values() if n):
        data = inputs.get(name, b"")
        media_type, problem = sniff(data)
        if problem:
            rejected[name] = problem
        else:
            served[name] = (data, media_type)
    return AssetFiles(mapping, served, rejected)


def sniff(data: bytes) -> tuple[str, str]:
    """(media type, "") for an image WeasyPrint may show, or ("", why not)."""
    media_type = raster_type(data)
    if media_type:
        return media_type, pixel_problem(data)
    if looks_like_svg(data):
        return "image/svg+xml", ""
    return "", NOT_AN_IMAGE


def data_source(src: str) -> tuple[str | None, str]:
    """What an <img> with a data: URL keeps: the URL, when it is short enough and holds an image WeasyPrint may
    show; else None and why not."""
    if len(src) > MAX_DATA_URL:
        return None, f"it is a data: URL of {len(src):,} characters; the renderer reads at most {MAX_DATA_URL:,}"
    found = data_url(src)
    problem = NOT_A_DATA_URL if found is None else sniff(found[0])[1]
    return (None, problem) if problem else (src, "")


def raster_type(data: bytes) -> str:
    for signature, media_type in RASTERS:
        if data.startswith(signature):
            return media_type
    return "image/webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else ""


def looks_like_svg(data: bytes) -> bool:
    head = data[:4096].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    return head.startswith((b"<?xml", b"<svg", b"<!--", b"<!doctype svg")) and b"<svg" in data[:65536].lower()


def pixel_problem(data: bytes) -> str:
    """Why a raster image is left out ("" when it is fine), from its header only."""
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        return TOO_MANY_PIXELS
    except DECODE_ERRORS:
        return "it is not a readable image"
    return TOO_MANY_PIXELS if width * height > MAX_PIXELS else ""


def link_images(root: Any, files: AssetFiles) -> list[list[str]]:
    """Point every <img> at its served image, or remove its src; the sources left out, with reasons."""
    missing: dict[str, str] = {}
    for element in root.iter("img"):
        src = clean_url(element.get("src"))
        if not src:
            continue
        target, reason = files.resolve(src)
        if target is None:
            element.attrib.pop("src", None)
        else:
            element.set("src", target)
        if reason and len(missing) < MAX_MISSING:
            missing[shortened(src, MAX_REPORTED)] = reason
    return [[src, reason] for src, reason in missing.items()]


def shortened(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


class RefusedURL(ValueError):
    """A URL the renderer does not load. WeasyPrint logs it and leaves the resource out."""


def served_url(url: str, served: Mapping[str, tuple[bytes, str]]) -> tuple[bytes, str] | None:
    """The bytes and media type the renderer may use for url, or None."""
    scheme, _, rest = url.partition(":")
    scheme = scheme.lower()
    if scheme == ASSET_SCHEME:
        return served.get(rest)
    if scheme == "data" and len(url) <= MAX_DATA_URL:
        return data_url(url)
    return None


def data_url(url: str) -> tuple[bytes, str] | None:
    try:
        response = DataHandler().data_open(Request(url))
    except (ValueError, URLError):
        return None
    return response.read(), response.headers.get_content_type()


def job_fetcher(served: Mapping[str, tuple[bytes, str]]) -> Any:
    """A WeasyPrint URL fetcher that serves served_url's answers and refuses every other URL."""
    from weasyprint.urls import URLFetcher, URLFetcherResponse

    class JobFetcher(URLFetcher):
        def fetch(self, url: str, headers: Any = None) -> URLFetcherResponse:
            found = served_url(url, served)
            if found is None:
                raise RefusedURL(f"{url.partition(':')[0]}: addresses are not loaded by write_pdf's renderer")
            return URLFetcherResponse(url, found[0], {"Content-Type": found[1]})

    return JobFetcher(allowed_protocols=(), allow_redirects=False)


# --- fonts -------------------------------------------------------------------------------------------


def requested_fonts(root: Any) -> list[str]:
    """Font families named in the document's CSS (style elements and attributes), generic ones aside."""
    texts = [element.text or "" for element in root.iter("style")]
    texts += [element.get("style") for element in root.iter() if element.get("style")]
    found: dict[str, None] = {}
    for text in texts:
        for match in FONT_FAMILY.finditer(text):
            found.update(dict.fromkeys(family_names(match[1])))
    return list(found)


def family_names(value: str) -> list[str]:
    names = (part.strip().strip("\"'").strip() for part in value.replace("!important", "").split(","))
    return [shortened(name, MAX_FONT_NAME) for name in names if name and name.lower() not in GENERIC_FAMILIES]


def missing_fonts(requested: list[str]) -> list[str]:
    if not requested:
        return []
    installed = installed_families()
    return [name for name in requested if name.lower() not in installed][:MAX_FONTS]


def installed_families() -> set[str]:
    """Every family name fontconfig knows (lower case), from the configuration the render used."""
    from weasyprint.text.ffi import ffi, fontconfig

    fonts = fontconfig.FcConfigGetFonts(ffi.NULL, fontconfig.FcSetSystem)
    value = ffi.new("FcChar8 **")
    names: set[str] = set()
    for index in range(fonts.nfont if fonts != ffi.NULL else 0):
        names.update(pattern_families(fonts.fonts[index], value, ffi, fontconfig))
    return names


def pattern_families(pattern: Any, value: Any, ffi: Any, fontconfig: Any) -> Iterator[str]:
    index = 0
    while fontconfig.FcPatternGetString(pattern, b"family", index, value) == fontconfig.FcResultMatch:
        yield ffi.string(value[0]).decode("utf-8", "replace").lower()
        index += 1
