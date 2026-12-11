"""PDF reading: the converter's result, checked before anything in it reaches Claude. It comes from a
worker that parsed a hostile file, so every field must have exactly the expected type and range, the pages
must be the consecutive pages asked for, and every image must be a JPEG or WebP of at most MAX_SIDE pixels
(as the converter reports) and IMAGE_MAX_BASE64 characters, named once. Anything else is a SandboxError.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ubique_hub.documents import pdf_read_layout as layout
from ubique_hub.documents.types import Converted, SandboxError

BAD_RESULT = "The PDF converter returned an invalid result; the document was not shown."

STOPS = frozenset({"end", "length", "room", "time"})
KINDS = frozenset({"text", "picture", "empty"})
RENDER_STATUSES = frozenset({"shown", layout.ROOM, layout.TIME, layout.LARGE, layout.FAILED})
NONE = type(None)

RESULT_FIELDS = {"total": int, "start": int, "stopped": str, "sections": list}
SECTION_FIELDS = {"index": int, "text": str, "kind": str, "cut": (list, NONE), "render": (dict, NONE), "images": list, "skipped": dict}
RENDER_FIELDS = {"status": str, "file": str, "width": int, "height": int}
IMAGE_FIELDS = {"number": int, "file": str, "width": int, "height": int, "shown_width": int, "shown_height": int}


@dataclass(frozen=True)
class Picture:
    data: bytes
    mime_type: str


@dataclass(frozen=True)
class ShownImage:
    number: int
    width: int
    height: int
    shown_width: int
    shown_height: int
    picture: Picture


@dataclass(frozen=True)
class Render:
    status: str
    width: int
    height: int
    picture: Picture | None


@dataclass(frozen=True)
class PageRead:
    index: int
    text: str
    kind: str
    cut: tuple[int, int] | None
    render: Render | None
    images: tuple[ShownImage, ...]
    skipped: Mapping[str, int]


@dataclass(frozen=True)
class PdfRead:
    total: int
    start: int
    stopped: str
    sections: tuple[PageRead, ...]


def bad() -> SandboxError:
    return SandboxError(BAD_RESULT)


def require(condition: bool) -> None:
    if not condition:
        raise bad()


def record(value: Any, fields: Mapping[str, type | tuple[type, ...]]) -> dict[str, Any]:
    """value, when it is a dict with exactly these keys and each value of exactly its type (a bool is not
    an int)."""
    require(isinstance(value, dict) and set(value) == set(fields))
    for name, kinds in fields.items():
        require(type(value[name]) in (kinds if isinstance(kinds, tuple) else (kinds,)))
    return value


def parse(converted: Converted) -> PdfRead:
    data = record(converted.data, RESULT_FIELDS)
    files = Files(converted.files)
    sections = tuple(parse_section(item, files) for item in data["sections"])
    total, start = data["total"], data["start"]
    require(total >= 1 and start >= 0 and data["stopped"] in STOPS)
    require([section.index for section in sections] == list(range(start, start + len(sections))))
    require(start + len(sections) <= total if sections else start >= total)
    files.require_all_taken()
    return PdfRead(total, start, data["stopped"], sections)


def parse_section(value: Any, files: "Files") -> PageRead:
    item = record(value, SECTION_FIELDS)
    check_kind(item)
    images = parse_images(item["images"], files)
    render = parse_render(item["render"], files) if item["render"] is not None else None
    text = item["text"]
    return PageRead(item["index"], text, item["kind"], parse_cut(item["cut"], text), render, images, parse_skipped(item["skipped"]))


def check_kind(item: Mapping[str, Any]) -> None:
    """Text only on a text page, a rendering exactly on a picture page, embedded images only on a text page."""
    kind = item["kind"]
    require(kind in KINDS and (kind == "text" or item["text"] == ""))
    require((item["render"] is not None) == (kind == "picture"))
    require(kind == "text" or not item["images"])


def parse_images(values: list[Any], files: "Files") -> tuple[ShownImage, ...]:
    images = tuple(parse_image(image, files) for image in values)
    require([image.number for image in images] == sorted({image.number for image in images}))
    return images


def parse_cut(value: list[Any] | None, text: str) -> tuple[int, int] | None:
    if value is None:
        return None
    require(len(value) == 2 and all(type(number) is int for number in value))
    shown, total = value
    require(shown == len(text) <= total)
    return shown, total


def parse_skipped(value: dict[str, Any]) -> dict[str, int]:
    require(all(reason in layout.SKIP_REASONS and type(count) is int and count > 0 for reason, count in value.items()))
    return dict(value)


def parse_render(value: Any, files: "Files") -> Render:
    item = record(value, RENDER_FIELDS)
    status, width, height = item["status"], item["width"], item["height"]
    require(status in RENDER_STATUSES and width >= 0 and height >= 0)
    if status != "shown":
        require(item["file"] == "")
        return Render(status, width, height, None)
    require(0 < width <= layout.MAX_SIDE and 0 < height <= layout.MAX_SIDE)
    return Render(status, width, height, files.take(item["file"]))


def parse_image(value: Any, files: "Files") -> ShownImage:
    item = record(value, IMAGE_FIELDS)
    require(item["number"] >= 1 and item["width"] >= 1 and item["height"] >= 1)
    require(0 < item["shown_width"] <= layout.MAX_SIDE and 0 < item["shown_height"] <= layout.MAX_SIDE)
    sizes = (item["width"], item["height"], item["shown_width"], item["shown_height"])
    return ShownImage(item["number"], *sizes, files.take(item["file"]))


class Files:
    """The converter's image files, each to be named exactly once."""

    def __init__(self, files: Mapping[str, bytes]):
        self.files = files
        self.taken: set[str] = set()

    def take(self, name: str) -> Picture:
        data = self.files.get(name)
        require(name not in self.taken and isinstance(data, bytes))
        assert isinstance(data, bytes)
        require(layout.base64_size(len(data)) <= layout.IMAGE_MAX_BASE64)
        self.taken.add(name)
        return Picture(data, mime_type(data))

    def require_all_taken(self) -> None:
        require(set(self.files) == self.taken)


def mime_type(data: bytes) -> str:
    """The MIME type of a JPEG or WebP, by its first bytes; anything else is refused."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    require(data[:4] == b"RIFF" and data[8:12] == b"WEBP")
    return "image/webp"
