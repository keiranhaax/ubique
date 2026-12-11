"""read_file with isUrl: the page is fetched on the device (the agent's /v1/fetch), never on the hub,
and read in full up to the response budget. URLs cannot be paged with offset/length, as in DC. A
document behind a URL (by its content type, or a binary body with a document extension) goes to its
format instead (files_documents.read_url); this module renders text pages.
"""

import base64
import binascii
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ubique_hub.errors import AgentProtocolError
from ubique_hub.files_common import FileToolError

SNIFF_BYTES = 8192
"""Bytes checked for NUL, the same sniff the agent uses for files."""

BYTES_PER_CHAR = 4
"""The fetch asks for this many bytes per character of the response budget (the most UTF-8 needs)."""

ERROR_SNIPPET = 1000

URL_CUT = (
    "[The page is longer than the response limit of {limit:,} characters; this is its beginning. "
    "URLs are read in full and cannot be paged: to read the rest, save the page to a file on the device "
    "(for example with curl in start_process) and read that file with offset and length.]"
)


@dataclass(frozen=True)
class Fetched:
    url: str
    final_url: str
    status: int
    content_type: str
    text: str | None
    data: bytes
    size: int
    truncated: bool


def parse_fetch(device_id: str, reply: Mapping[str, Any]) -> Fetched:
    """The agent's fetch reply; data arrives base64-encoded, as Go encodes []byte."""
    try:
        text = reply.get("text")
        return Fetched(
            url=str(reply["url"]),
            final_url=str(reply.get("finalUrl") or reply["url"]),
            status=int(reply["status"]),
            content_type=str(reply.get("contentType") or ""),
            text=None if text is None else str(text),
            data=base64.b64decode(reply.get("data") or "", validate=True),
            size=int(reply.get("size") or 0),
            truncated=bool(reply.get("truncated")),
        )
    except (KeyError, TypeError, ValueError, binascii.Error):
        raise AgentProtocolError(device_id, "the fetch reply is missing fields or has bad data") from None


def body_text(fetched: Fetched) -> str | None:
    """The body as text, or None when it is binary. The agent only sends text for textual, valid UTF-8
    bodies; bytes without NUL that decode (or that are text/* or were cut inside a character at the
    fetch limit) still read as text."""
    if fetched.text is not None:
        return fetched.text
    data = fetched.data
    if b"\x00" in data[:SNIFF_BYTES]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as e:
        if e.start >= len(data) - 3 or fetched.content_type.lower().startswith("text/"):
            return data.decode("utf-8", errors="replace")
        return None


def url_header(device_id: str, fetched: Fetched) -> str:
    moved = f", redirected to {fetched.final_url}" if fetched.final_url != fetched.url else ""
    kind = fetched.content_type or "no content type"
    return f"[Read {fetched.url} on device {device_id}: HTTP {fetched.status}, {kind}, {fetched.size:,} bytes{moved}]"


def http_error(device_id: str, fetched: Fetched, text: str | None) -> FileToolError:
    message = f"Fetching {fetched.url} on device {device_id} returned HTTP {fetched.status}."
    if text:
        message += f" The response began:\n{text[:ERROR_SNIPPET]}"
    return FileToolError(message)


def render_url(device_id: str, fetched: Fetched, limit: int) -> str:
    """read_file's text for a fetched URL that is not a document, within limit characters; an HTTP error
    status or a binary body raises."""
    text = body_text(fetched)
    if fetched.status >= 400:
        raise http_error(device_id, fetched, text)
    if text is None:
        raise FileToolError(
            f"{fetched.url} returned binary content ({fetched.content_type or 'no content type'}, "
            f"{fetched.size:,} bytes), which read_file does not show as text."
        )
    full = f"{url_header(device_id, fetched)}\n\n{text}"
    if len(full) <= limit and not fetched.truncated:
        return full
    note = URL_CUT.format(limit=limit)
    return cut_text(full, limit - len(note) - 2) + "\n\n" + note


def cut_text(text: str, room: int) -> str:
    """The first room characters of text, ending at a line break when one falls in the second half."""
    newline = text.rfind("\n", 0, room)
    return text[: newline + 1] if newline >= room // 2 else text[:room]
