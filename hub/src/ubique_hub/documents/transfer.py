"""Bytes between the hub and a device's agent, for documents.

- `read_document(call, path)`: a whole file from /v1/fs/read_bytes, at most MAX_DOCUMENT_BYTES, with its
  SHA-256 (checked against the bytes, so a file that changed while it was read is caught). `read_bytes` is
  its second half, for a caller that has done the fs/stat itself.
- `write_document(call, path, data, if_match=...)`: bytes to /v1/fs/write (`data`, a rewrite that keeps
  the file's links, owner and attributes).
  Pass the SHA-256 of the version you read as if_match when changing a file the hub read, or IF_ABSENT
  when creating one: a file changed (or created) in between is never overwritten, and Claude is told.
- `fetch_document(call, url, max_bytes)`: a URL fetched on the device (/v1/fetch), never on the hub.
  `fetch` is the same without room, for a page read as text; `keep_fetched` takes room for such a page
  once it turns out to be a document.
- `FileSource` and `UrlSource`: what a read handler gets, with `await source.load()` for the bytes.

Everything runs inside the call's Budget: each agent request carries the time left. Every document byte
moved here first takes room (room.py), the bound on what all calls together hold; a call that finds none
is refused with a busy message before anything moves. A load that fails or is refused gives its room back
at once (room_unless_refused), and so does a fetched body the caller throws away (drop_fetched).

The cap: one read_bytes call returns at most 32 MiB, and the hub holds a document several times over while
it moves it (the base64 in the JSON reply, its decoded text, the bytes), about 4 times its size at the
peak. The hub unit's MemoryMax (hub/deploy/ubique-hub.service) covers the hub and its sandbox workers
together, and a worker needs room to parse what it gets. 16 MiB covers ordinary PDFs, office files and
photos and keeps one document's peak in the hub near 64 MiB; room.py bounds how many are held at once.
"""

import base64
import binascii
import contextlib
import hashlib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from ubique_hub.documents import room
from ubique_hub.errors import AgentProtocolError, Conflict
from ubique_hub.files_common import FileToolError
from ubique_hub.files_web import Fetched, parse_fetch

if TYPE_CHECKING:
    from ubique_hub.tools import ToolCall

MAX_DOCUMENT_BYTES = 16 * 1024 * 1024
"""The largest document the hub moves and converts (see the module docstring)."""

IF_ABSENT = "absent"
"""write_document's if_match value for "only if the file does not exist yet" (the agent's fsops.IfAbsent)."""

FETCH_TIMEOUT_MS = 30_000

TOO_LARGE = (
    "{name} on device {device} is {size} bytes; the hub converts documents of at most {limit:,} bytes "
    "({mib:g} MiB). Split or convert it on the device with start_process, or read a smaller file."
)

CHANGED_WHILE_READING = "{path} on device {device} changed while the hub was reading it. Read it again."

CHANGED_SINCE_READ = (
    "{path} on device {device} changed after the hub read it, so the hub did not overwrite it: another "
    "program or call wrote to it in between. Read it again and repeat the change."
)

BUSY = (
    "The hub is busy with other documents and has no room right now for {what}, so it {outcome}. "
    "Try again in a moment."
)

EXISTS_NOW = (
    "{path} on device {device} already exists, so the hub did not overwrite it. Choose another name, or "
    "read the existing file and change it instead."
)


@dataclass(frozen=True)
class Document:
    """A whole document as bytes."""

    name: str
    """The path or URL as Claude gave it."""
    data: bytes
    sha256: str
    """Lower-case hex SHA-256 of data."""
    media_type: str = ""
    """The Content-Type a URL was served with; empty for files."""

    @property
    def size(self) -> int:
        return len(self.data)


class Source(Protocol):
    """Where a read handler's document comes from."""

    name: str
    is_url: bool

    async def load(self, max_bytes: int = MAX_DOCUMENT_BYTES) -> Document: ...


def take_room(size: int, what: str, outcome: str) -> None:
    """Take room for size document bytes (room.py), or raise the busy refusal: "... no room right now for
    <what>, so it <outcome>. ..."."""
    room.take(size, BUSY.format(what=what, outcome=outcome))


@contextlib.contextmanager
def room_unless_refused(size: int, what: str, outcome: str) -> Iterator[None]:
    """take_room for the bytes the body moves, given back at once if the body raises: bytes that are refused
    or never arrive hold no room until the call ends."""
    take_room(size, what, outcome)
    try:
        yield
    except BaseException:
        room.give_back(size)
        raise


def too_large(name: str, device: str, size: int | None, limit: int) -> FileToolError:
    """The refusal of a document over limit bytes; size None means "more than limit" (a cut fetch)."""
    shown = f"more than {limit:,}" if size is None else f"{size:,}"
    return FileToolError(TOO_LARGE.format(name=name, device=device, size=shown, limit=limit, mib=limit / 2**20))


# --- reading files -----------------------------------------------------------------------------------


async def read_document(call: "ToolCall", path: str, *, max_bytes: int = MAX_DOCUMENT_BYTES) -> Document:
    """The whole file at path on call's device, at most max_bytes, with its SHA-256. The size is checked
    with fs/stat first, so a file over the cap is refused without moving its bytes."""
    device = call.client.device.id
    stat = await call.client.fs_stat(call.budget, path=path)
    if stat.get("type") == "directory":
        raise FileToolError(f"{path} on device {device} is a directory, not a file.")
    size = int(stat.get("size") or 0)
    if size > max_bytes:
        raise too_large(path, device, size, max_bytes)
    return await read_bytes(call, path, size, max_bytes=max_bytes)


async def read_bytes(call: "ToolCall", path: str, size: int, *, max_bytes: int) -> Document:
    """The whole file at path, which fs/stat found to be size bytes (at most max_bytes). Room for size bytes
    is taken first, and the read asks for one byte more than that, so a file that grew since the stat is
    refused as changed (or too large) instead of being held past its room. A refused read gives its room
    back."""
    device = call.client.device.id
    with room_unless_refused(size, f"{path} on device {device} ({size:,} bytes)", "read nothing"):
        reply = await call.client.fs_read_bytes(call.budget, path=path, offset=0, length=size + 1, hash=True)
        return parse_bytes_reply(device, path, reply, max_bytes=max_bytes)


def parse_bytes_reply(device: str, path: str, reply: Mapping[str, Any], *, max_bytes: int) -> Document:
    """The document in a read_bytes reply for the whole file: refused when it is over max_bytes (it grew
    since the stat) or when its bytes do not match the hash the agent took of the file (it changed)."""
    try:
        data = base64.b64decode(reply["data"] or "", validate=True)
        size, eof, expected = int(reply["size"]), bool(reply["eof"]), str(reply["sha256"]).lower()
    except (KeyError, TypeError, ValueError, binascii.Error):
        raise AgentProtocolError(device, "the read_bytes reply is missing fields or has bad data") from None
    if size > max_bytes or len(data) > max_bytes:
        raise too_large(path, device, max(size, len(data)), max_bytes)
    digest = hashlib.sha256(data).hexdigest()
    if not eof or len(data) != size or digest != expected:
        raise FileToolError(CHANGED_WHILE_READING.format(path=path, device=device))
    return Document(path, data, digest)


@dataclass(frozen=True)
class FileSource:
    """A document at a path on the call's device, read when the handler asks for it."""

    call: "ToolCall"
    name: str
    is_url = False

    async def load(self, max_bytes: int = MAX_DOCUMENT_BYTES) -> Document:
        return await read_document(self.call, self.name, max_bytes=max_bytes)


# --- writing files -----------------------------------------------------------------------------------


async def write_document(call: "ToolCall", path: str, data: bytes, *, if_match: str | None = None) -> dict[str, Any]:
    """Write data to path on call's device (a rewrite that keeps the file itself) and return the agent's
    reply (path, size, sha256, created). if_match: the SHA-256 the file must still have, or IF_ABSENT;
    None writes always.
    Room for data is taken first: the bytes came from a conversion that has ended, and are held until the
    call ends."""
    device = call.client.device.id
    take_room(len(data), f"the new {path} on device {device} ({len(data):,} bytes)", "wrote nothing")
    body: dict[str, Any] = {"path": path, "data": base64.b64encode(data).decode("ascii"), "mode": "rewrite"}
    if if_match:
        body["ifMatch"] = if_match
    try:
        return await call.client.fs_write(call.budget, **body)
    except Conflict:
        message = EXISTS_NOW if if_match == IF_ABSENT else CHANGED_SINCE_READ
        raise FileToolError(message.format(path=path, device=device)) from None


# --- URLs --------------------------------------------------------------------------------------------


async def fetch(call: "ToolCall", url: str, max_bytes: int) -> Fetched:
    """url fetched on call's device, keeping at most max_bytes of the body. No room is taken: this is for a
    page read as text, which the response budget bounds like any text read."""
    wait = call.budget.clamp_wait_ms(None, default_ms=FETCH_TIMEOUT_MS, cap_ms=FETCH_TIMEOUT_MS)
    reply = await call.client.fetch(call.budget, url=url, maxBytes=max_bytes, timeout_ms=wait)
    return parse_fetch(call.client.device.id, reply)


async def fetch_document(call: "ToolCall", url: str, max_bytes: int) -> Fetched:
    """fetch for a document: room for max_bytes is taken before it, given back if the fetch fails, and cut
    down to the body's size after (held_room)."""
    with room_unless_refused(max_bytes, f"{url} on device {call.client.device.id} (up to {max_bytes:,} bytes)", "did not fetch it"):
        fetched = await fetch(call, url, max_bytes)
    room.give_back(max_bytes - held_room(fetched, max_bytes))
    return fetched


def held_room(fetched: Fetched, max_bytes: int) -> int:
    """The room a body from fetch_document(..., max_bytes) holds."""
    return min(max_bytes, body_size(fetched))


def drop_fetched(fetched: Fetched, max_bytes: int) -> None:
    """Give back the room of a body from fetch_document(..., max_bytes) that the caller throws away."""
    room.give_back(held_room(fetched, max_bytes))


def keep_fetched(call: "ToolCall", fetched: Fetched) -> None:
    """Take room for a body fetched without any (a page that turned out to be a document)."""
    size = body_size(fetched)
    take_room(size, f"{fetched.url} on device {call.client.device.id} ({size:,} bytes)", "did not convert it")


def body_size(fetched: Fetched) -> int:
    """The body's size as the hub holds it: the agent sends textual bodies as text and the rest as data."""
    return len(fetched.text) if fetched.text is not None else len(fetched.data)


def fetched_bytes(fetched: Fetched) -> bytes:
    """The body as bytes: the agent sends textual bodies as text and the rest as data."""
    return fetched.text.encode("utf-8") if fetched.text is not None else fetched.data


@dataclass(frozen=True)
class UrlSource:
    """A document already fetched on the device for read_file with isUrl."""

    fetched: Fetched
    device: str
    is_url = True

    @property
    def name(self) -> str:
        return self.fetched.url

    async def load(self, max_bytes: int = MAX_DOCUMENT_BYTES) -> Document:
        data = fetched_bytes(self.fetched)
        if self.fetched.truncated:
            raise too_large(self.name, self.device, None, min(len(data), max_bytes))
        if len(data) > max_bytes:
            raise too_large(self.name, self.device, len(data), max_bytes)
        return Document(self.name, data, hashlib.sha256(data).hexdigest(), self.fetched.content_type)
