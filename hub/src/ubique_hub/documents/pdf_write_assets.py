"""write_pdf's images, hub side: what each <img> source the sandbox found means, and its bytes, loaded through
the device's agent. The renderer then serves only these bytes (pdf_write_convert.job_fetcher).

A source is:
- a device path: absolute, ~/..., or relative to the folder of the PDF being written (as a markdown file's
  images are relative to it). file: URLs name device paths too. Percent escapes are decoded as a browser
  would (%20 is a space).
- an http or https URL: fetched by the device (/v1/fetch), never by the hub, which has no business on the
  network on a document's behalf.
- data: URLs never come here: the renderer decodes them itself, up to a size.
- anything else (another scheme, //host/...) is not loaded.

Loading is bounded: at most MAX_IMAGES sources tried per call, MAX_IMAGE_BYTES each and MAX_TOTAL_BYTES in
all, one at a time, in the order the document names them. A device file costs two agent requests (fs/stat,
then fs/read_bytes; only the stat when it is a directory or larger than the room left), a URL one (fetch).
Each load takes the hub's document room first (room.py, through transfer), and a load whose bytes are
thrown away (refused, cut, an error page) gives it back at once. Device files go through the
agent's policy like any other read. A source that cannot be loaded is reported with a short reason; it
never fails the call.
"""

import posixpath
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

from ubique_hub.documents.transfer import drop_fetched, fetch_document, fetched_bytes, read_bytes
from ubique_hub.errors import AgentBadRequest, AgentError, AgentInternalError, NotFound, PermissionDenied, PolicyDenied
from ubique_hub.files_common import FileToolError
from ubique_hub.files_web import Fetched

if TYPE_CHECKING:
    from ubique_hub.tools import ToolCall

MiB = 1 << 20
MAX_IMAGES = 20
MAX_IMAGE_BYTES = 8 * MiB
MAX_TOTAL_BYTES = 24 * MiB
"""With the PDFs of a modify call (32 MiB at most) this stays inside the sandbox's 64 MiB of inputs."""

SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]+):")
TOO_MANY = f"write_pdf loads at most {MAX_IMAGES} images per call"
FULL = f"the images before it already take the {MAX_TOTAL_BYTES // MiB} MiB one call may load"
LOAD_ERRORS = (NotFound, PolicyDenied, PermissionDenied, AgentBadRequest, AgentInternalError, FileToolError)
REASONS: dict[type[Exception], str] = {
    NotFound: "not found on the device",
    PolicyDenied: "the device's policy does not allow reading it",
    PermissionDenied: "the device's user may not read it",
}


@dataclass(frozen=True)
class Location:
    kind: str
    """"file" (a device path) or "url" (fetched by the device)."""
    where: str


@dataclass
class Assets:
    """The images of one call: input bytes by name, each source's input name (None: not loaded), and the
    sources that were not loaded with their reasons."""

    inputs: dict[str, bytes] = field(default_factory=dict)
    mapping: dict[str, str | None] = field(default_factory=dict)
    missing: list[tuple[str, str]] = field(default_factory=list)
    tried: int = 0
    """Requests made to the device: at most MAX_IMAGES, whether they succeed or not, so a document full of
    missing images or slow URLs cannot spend the call's time."""

    @property
    def room(self) -> int:
        return MAX_TOTAL_BYTES - sum(len(data) for data in self.inputs.values())

    def take(self, src: str, outcome: bytes | str) -> None:
        if isinstance(outcome, str):
            self.mapping[src] = None
            self.missing.append((src, outcome))
            return
        name = f"image-{len(self.inputs)}"
        self.inputs[name] = outcome
        self.mapping[src] = name


def locate(src: str, base_dir: str) -> Location | str:
    """Where src is, or why it is not loaded."""
    scheme = SCHEME.match(src)
    if scheme is None:
        return device_path(src, base_dir)
    name = scheme[1].lower()
    if name in ("http", "https"):
        return Location("url", src)
    if name == "file":
        return file_url(src)
    return f"its {name}: address is not one write_pdf loads (device paths, file:, http, https and data: URLs)"


def device_path(src: str, base_dir: str) -> Location | str:
    if src.startswith("//"):
        return "it names another host (//...); use a device path or an http or https URL"
    path = unquote(src)
    if base_dir and not path.startswith(("/", "~")):
        path = posixpath.join(base_dir, path)
    return Location("file", path)


def file_url(src: str) -> Location | str:
    parts = urlsplit(src)
    if parts.netloc not in ("", "localhost"):
        return "it is a file: URL on another host"
    return Location("file", unquote(parts.path))


async def load_assets(call: "ToolCall", sources: Sequence[str], base_dir: str) -> Assets:
    """Each source's bytes, in order, within the bounds; base_dir is the folder relative paths start from."""
    assets = Assets()
    for src in sources:
        assets.take(src, await load(call, locate(src, base_dir), assets))
    return assets


async def load(call: "ToolCall", location: Location | str, assets: Assets) -> bytes | str:
    if isinstance(location, str):
        return location
    if assets.tried >= MAX_IMAGES:
        return TOO_MANY
    assets.tried += 1
    limit = min(MAX_IMAGE_BYTES, assets.room)
    if limit <= 0:
        return FULL
    try:
        if location.kind == "url":
            return await fetch_image(call, location.where, limit)
        return await read_image(call, location.where, limit)
    except LOAD_ERRORS as e:
        return reason(e)


async def read_image(call: "ToolCall", path: str, limit: int) -> bytes | str:
    stat = await call.client.fs_stat(call.budget, path=path)
    if stat.get("type") == "directory":
        return "it is a directory"
    size = int(stat.get("size") or 0)
    if size > limit:
        return too_large(size, limit)
    return (await read_bytes(call, path, size, max_bytes=limit)).data


async def fetch_image(call: "ToolCall", url: str, limit: int) -> bytes | str:
    """The image's bytes, or why not; a body thrown away (an error page, a fetch cut at limit) gives its room
    back at once."""
    fetched = await fetch_document(call, url, limit)
    problem = fetch_problem(fetched, limit)
    if problem:
        drop_fetched(fetched, limit)
        return problem
    return fetched_bytes(fetched)


def fetch_problem(fetched: Fetched, limit: int) -> str:
    if fetched.status >= 400:
        return f"the device got HTTP {fetched.status} for it"
    if fetched.truncated:
        return too_large(None, limit)
    return ""


def too_large(size: int | None, limit: int) -> str:
    """size None: a fetch the device cut at limit."""
    what = "it is larger" if size is None else f"it is {size:,} bytes, more"
    return (
        f"{what} than the {limit:,} bytes left for images in this call (at most {MAX_IMAGE_BYTES // MiB} MiB each, "
        f"{MAX_TOTAL_BYTES // MiB} MiB in all)"
    )


def reason(error: Exception) -> str:
    known = REASONS.get(type(error))
    if known:
        return known
    return error.agent_message if isinstance(error, AgentError) else str(error)
