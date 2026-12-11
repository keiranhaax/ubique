"""The file tools' dispatch to document formats (ubique_hub.documents): one entry per operation, each
refusing what the format does not offer and checking the parameters only some formats use, then the
document reads of read_multiple_files and read_file with isUrl.

A path whose extension names no format is text and never comes here.
"""

import asyncio
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from ubique_hub.budget import ContentBlock
from ubique_hub.documents import catalog
from ubique_hub.documents.formats import Format, ReadRequest, check_options, handler
from ubique_hub.documents.room import scope as room_scope
from ubique_hub.documents.transfer import (
    MAX_DOCUMENT_BYTES,
    FileSource,
    Source,
    UrlSource,
    fetch,
    fetch_document,
    keep_fetched,
)
from ubique_hub.documents.types import ConversionError, SandboxError
from ubique_hub.errors import AgentBadRequest, AgentInternalError, NotFound, PermissionDenied, PolicyDenied
from ubique_hub.files_common import FileToolError, UnsupportedFormat
from ubique_hub.files_multi import DocumentRead
from ubique_hub.files_web import BYTES_PER_CHAR, Fetched, body_text, http_error, render_url

if TYPE_CHECKING:
    from ubique_hub.tools import ToolCall, ToolOutput

DOCUMENTS_AT_ONCE = 2
"""Documents read_multiple_files loads and converts at the same time. Each one takes its room (room.py,
shared by all calls) for as long as it is read and converted, and gives it back before the next starts."""

PER_FILE_ERRORS = (
    UnsupportedFormat,
    FileToolError,  # with room.NoRoom: a document the hub had no room for
    ConversionError,
    SandboxError,
    NotFound,
    PolicyDenied,
    PermissionDenied,
    AgentBadRequest,
    AgentInternalError,
)
"""Failures read_multiple_files reports inside the file's section. Device-level failures (offline,
wrong token, disabled, timeouts) still fail the whole call."""


async def read_document(
    call: "ToolCall", fmt: Format, source: Source, arguments: Mapping[str, Any], *, tool: str, room: int
) -> list[ContentBlock]:
    read = handler(fmt, "read", tool, source.name)
    check_options(fmt, "read", tool, arguments, source.name)
    return await read(call, source, ReadRequest(tool, arguments, room))


async def write_document(call: "ToolCall", fmt: Format, path: str, content: str, mode: str) -> str:
    write = handler(fmt, "write", call.tool, path)
    return await write(call, path, content, mode)


async def edit_document(call: "ToolCall", fmt: Format, path: str, arguments: Mapping[str, Any]) -> str:
    edit = handler(fmt, "edit", call.tool, path)
    check_options(fmt, "edit", call.tool, arguments, path)
    return await edit(call, path, arguments)


async def document_info(call: "ToolCall", path: str, stat: Mapping[str, Any]) -> list[str]:
    """Extra get_file_info lines from the path's format (none for text and most formats)."""
    fmt = catalog.for_path(path)
    if fmt is None or fmt.info is None:
        return []
    return await fmt.info(call, path, stat)


# --- read_multiple_files ---------------------------------------------------------------------------


def demand(fmt: Format, path: str, limit: int) -> int:
    """How many characters a document asks for in read_multiple_files (its name appears in its text)."""
    return limit if fmt.multi_room is None else fmt.multi_room + len(path)


async def read_document_item(
    call: "ToolCall", path: str, fmt: Format, room: int, gate: asyncio.Semaphore
) -> DocumentRead:
    try:
        async with gate:
            with room_scope():
                source = FileSource(call, path)
                blocks = await read_document(call, fmt, source, {}, tool="read_multiple_files", room=room)
    except PER_FILE_ERRORS as e:
        return DocumentRead(path, error=str(e))
    return DocumentRead(path, blocks=tuple(blocks))


# --- read_file with isUrl --------------------------------------------------------------------------

ANSWER_CHANGED = (
    "{url} answered differently when the hub fetched it again in full on device {device}: first {first}; "
    "then {second}. The hub read neither answer as a document. Read it again."
)


async def fetch_url(call: "ToolCall", url: str, max_bytes: int, *, document: bool) -> Fetched:
    """url fetched on the device: for a document (taking room for it, transfer.fetch_document) or as a page."""
    fetching = fetch_document if document else fetch
    try:
        return await fetching(call, url, max_bytes)
    except (AgentInternalError, AgentBadRequest) as e:
        raise FileToolError(f"Could not fetch {url} on device {call.client.device.id}: {e.agent_message}") from None


def url_format(fetched: Fetched, text: str | None) -> Format | None:
    """The document format of a fetched URL: by its content type, else (for a binary body only) by the
    extension of the URL it came from. A text page behind a document-looking URL stays text."""
    fmt = catalog.for_media_type(fetched.content_type)
    if fmt is None and text is None:
        fmt = catalog.for_url(fetched.final_url) or catalog.for_url(fetched.url)
    return fmt


def answer_format(device: str, fetched: Fetched) -> Format | None:
    """The document format of a fetched URL (None: a text page), after refusing an HTTP error status."""
    text = body_text(fetched)
    if fetched.status >= 400:
        raise http_error(device, fetched, text)
    return url_format(fetched, text)


def answer(fetched: Fetched) -> str:
    return f"HTTP {fetched.status}, {fetched.content_type or 'no content type'}"


async def read_url(call: "ToolCall", url: str) -> "ToolOutput":
    """read_file with isUrl: fetched on the device. A URL whose name looks like a document is fetched up
    to the document cap at once, with room for it; any other is fetched for text, and when it turns out
    to be a document, whole_document makes sure the hub has all of it."""
    device, limit = call.client.device.id, call.budget.response_chars
    named = catalog.for_url(url) is not None
    fetched = await fetch_url(call, url, MAX_DOCUMENT_BYTES if named else limit * BYTES_PER_CHAR, document=named)
    fmt = answer_format(device, fetched)
    if fmt is None:
        return render_url(device, fetched, limit)
    handler(fmt, "read", "read_file", url)  # a refused format is refused before any second fetch
    if not named:
        fetched = await whole_document(call, url, fmt, fetched)
    return await read_document(call, fmt, UrlSource(fetched, device), call.arguments, tool="read_file", room=limit)


async def whole_document(call: "ToolCall", url: str, fmt: Format, page: Fetched) -> Fetched:
    """A page fetched for text that is a document of format fmt, whole and with room taken for it: the page
    itself when the text cap did not cut it, else a second fetch. The second answer is read only when it
    is a success of the same format; a URL that answers differently each time is refused, so an error
    page or another format never reaches fmt's converter."""
    if not page.truncated:
        keep_fetched(call, page)
        return page
    again = await fetch_url(call, url, MAX_DOCUMENT_BYTES, document=True)
    if again.status >= 400 or url_format(again, body_text(again)) is not fmt:
        device = call.client.device.id
        raise FileToolError(ANSWER_CHANGED.format(url=url, device=device, first=answer(page), second=answer(again)))
    return again
