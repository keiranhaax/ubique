"""Images (PNG, JPEG, GIF, WebP): read_file and read_multiple_files show them as viewable MCP image
content after a one-line description. This is the worked example of a document format (hub/README.md,
"Writing a document format").

Hub side (this module, in the hub process): work out how many bytes the image may take in this reply,
load the document (from the device, or the URL the device fetched), run the converter in the sandbox,
check what came back, and build the blocks. Worker side (images_convert.py, inside the sandbox): decode
with Pillow, refuse decompression bombs, keep the first frame of an animation, downscale and re-encode
until it fits.

The reply has to fit the response budget with the base64 counted, so one image takes at most
IMAGE_MAX_BASE64 characters (about 75 KB of base64, 56 KB of image) and less when the budget or its share
of read_multiple_files is smaller. offset and length do not apply to images and are ignored, as they are
for URLs; sheet, range and options are refused. write_file and edit_block never change an image.
"""

import base64
from dataclasses import dataclass, fields
from typing import TYPE_CHECKING

import mcp_types as t

from ubique_hub.budget import ContentBlock
from ubique_hub.documents.formats import Format, ReadRequest
from ubique_hub.documents.sandbox import run_job
from ubique_hub.documents.types import ConversionError, Converted, SandboxError
from ubique_hub.files_common import FileToolError

if TYPE_CHECKING:
    from ubique_hub.documents.transfer import Source
    from ubique_hub.tools import ToolCall

KIND = "image"
CONVERTER = "images_convert.render_image"

IMAGE_MAX_BASE64 = 75_000
"""Most base64 characters one image takes: about 75 KB of the 100,000-character budget."""
MIN_IMAGE_BASE64 = 1_000
"""Below this there is no point converting: the image would be a thumbnail too small to read."""
MAX_SIDE = 1568
"""Longest side of a re-encoded image, in pixels: larger images are scaled to this by Claude anyway."""
LINE_RESERVE = 260
"""Characters the description line takes besides the name and the device id, at its longest."""

MIME_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "GIF": "image/gif", "WEBP": "image/webp"}
SIGNATURES = {
    "PNG": (b"\x89PNG\r\n\x1a\n",),
    "JPEG": (b"\xff\xd8\xff",),
    "GIF": (b"GIF87a", b"GIF89a"),
    "WEBP": (b"RIFF",),
}

IMAGE_CHANGE = (
    "{tool} cannot change image files ({path}): it writes text, and text written there would replace the image. "
    "To create or change an image, run a program on the device with start_process."
)

NO_ROOM = (
    "The response limit leaves no room to show {name} on device {device}: an image needs at least {need:,} "
    "characters here. Read it with read_file on its own, or with fewer files in read_multiple_files."
)

BAD_RESULT = "The image converter returned an invalid result; the image was not shown."


@dataclass(frozen=True)
class Shown:
    """What the converter reports, checked: the original image and the one to show."""

    format: str
    width: int
    height: int
    animated: bool
    shown_format: str
    shown_width: int
    shown_height: int
    reencoded: bool

    @property
    def mime_type(self) -> str:
        return MIME_TYPES[self.shown_format]


async def read_image(call: "ToolCall", source: "Source", request: ReadRequest) -> list[ContentBlock]:
    device = call.client.device.id
    max_bytes = image_bytes(request.room, source.name, device)
    document = await source.load()
    params = {"max_bytes": max_bytes, "max_side": MAX_SIDE}
    try:
        converted = await run_job(CONVERTER, {"image": document.data}, params, call.budget)
    except ConversionError as e:
        raise FileToolError(f"Cannot show {source.name} on device {device}: {e}") from None
    shown, block, shown_bytes = check_result(converted, max_bytes)
    line = describe(source.name, device, document.size, shown, shown_bytes)
    return [t.TextContent(type="text", text=line), block]


def image_bytes(room: int, name: str, device: str) -> int:
    """The most bytes the image may have so that it and its description fit in room characters."""
    base64_room = min(IMAGE_MAX_BASE64, room - LINE_RESERVE - len(name) - len(device))
    if base64_room < MIN_IMAGE_BASE64:
        need = MIN_IMAGE_BASE64 + LINE_RESERVE + len(name) + len(device)
        raise FileToolError(NO_ROOM.format(name=name, device=device, need=need))
    return base64_room // 4 * 3


def check_result(converted: Converted, max_bytes: int) -> tuple[Shown, t.ImageContent, int]:
    """The converter's result, trusted only once it checks out: it comes from the worker, which parsed a
    hostile file. Returns the report, the image block and the image's size in bytes."""
    image = converted.files.get("image")
    shown = parse_shown(converted.data)
    return shown, image_content(image, shown.shown_format, max_bytes), len(image or b"")


def image_content(image: object, fmt: str, max_bytes: int) -> t.ImageContent:
    """An MCP image block for bytes a worker made, after checking them: at most max_bytes, and starting
    like fmt ("PNG", "JPEG", "GIF" or "WEBP", as images_convert.fit and render_image name them) claims.
    Any format that returns images to Claude builds its blocks with this; anything else raises
    SandboxError."""
    if fmt not in SIGNATURES or not isinstance(image, bytes) or len(image) > max_bytes:
        raise SandboxError(BAD_RESULT)
    if not image.startswith(SIGNATURES[fmt]):
        raise SandboxError(BAD_RESULT)
    return t.ImageContent(type="image", data=base64.b64encode(image).decode("ascii"), mime_type=MIME_TYPES[fmt])


def parse_shown(data: object) -> Shown:
    if not isinstance(data, dict):
        raise SandboxError(BAD_RESULT)
    expected = {field.name: field.type for field in fields(Shown)}
    if set(data) != set(expected) or any(type(data[name]) is not kind for name, kind in expected.items()):
        raise SandboxError(BAD_RESULT)
    shown = Shown(**data)
    if shown.format not in MIME_TYPES or shown.shown_format not in MIME_TYPES:
        raise SandboxError(BAD_RESULT)
    return shown


def describe(name: str, device: str, size: int, shown: Shown, shown_bytes: int) -> str:
    """The line before the image: what the file is and what was done to show it."""
    head = f"[Image {name} on device {device}: {shown.format}, {size:,} bytes, {shown.width}x{shown.height} pixels"
    notes = ["animated, so only its first frame is shown"] if shown.animated else []
    notes.append(treatment(shown, shown_bytes))
    return f"{head}; {'; '.join(notes)}]"


def treatment(shown: Shown, shown_bytes: int) -> str:
    if not shown.reencoded:
        return "shown as is"
    encoded = f"re-encoded as {shown.shown_format} ({shown_bytes:,} bytes)"
    if shown.shown_width * shown.shown_height < shown.width * shown.height:
        return f"downscaled to {shown.shown_width}x{shown.shown_height} and {encoded} to fit the response limit"
    return encoded


FORMAT = Format(
    kind=KIND,
    extensions=frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"}),
    media_types=frozenset(MIME_TYPES.values()),
    read=read_image,
    refusals={"write": IMAGE_CHANGE, "edit": IMAGE_CHANGE},
    multi_room=IMAGE_MAX_BASE64 + LINE_RESERVE,
)
