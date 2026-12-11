"""File tools: read_file, read_multiple_files, write_file, edit_block, create_directory, list_directory,
move_file and get_file_info. Each runs on the selected device through its agent's /v1/fs and /v1/fetch
endpoints; the formatting and paging live in the ubique_hub.files_* modules.

A path whose extension names a document format (ubique_hub.documents.catalog: images, PDF, DOCX, Excel,
.xls) goes to that format: files_documents dispatches it, the format refuses what it does not offer
(.xls everything, images any change, PDFs write_file and edit_block, which go to write_pdf) and checks
the parameters only some formats use. Every other path is a text file, handled here as before.
"""

import asyncio
from typing import Any

from ubique_hub.budget import ContentBlock, truncate_text
from ubique_hub.documents import catalog
from ubique_hub.documents.formats import Format
from ubique_hub.documents.transfer import FileSource
from ubique_hub.errors import (
    AlreadyExists,
    BinaryContent,
    CountMismatch,
    NoMatch,
    NotFound,
    ToolInputError,
)
from ubique_hub.files_common import (
    DOCUMENT_ARGUMENTS,
    EDIT_MODES,
    FileToolError,
    count_lines,
    refuse_arguments,
    whole_number,
)
from ubique_hub.files_documents import (
    DOCUMENTS_AT_ONCE,
    PER_FILE_ERRORS,
    demand,
    document_info,
    edit_document,
    read_document,
    read_document_item,
    read_url,
    write_document,
)
from ubique_hub.files_multi import DocumentRead, document_rooms, render_multiple
from ubique_hub.files_pages import FileRead, Page, parse_page, render_read
from ubique_hub.files_render import (
    LIST_CONTINUE,
    count_mismatch_message,
    edit_message,
    found_count,
    no_match_message,
    parse_near_miss,
    render_info,
    render_listing,
    write_message,
)
from ubique_hub.tools import ToolCall, ToolOutput, tool

MAX_PARALLEL_READS = 8
DEFAULT_DEPTH = 2

BINARY = (
    "{path} on device {device} is a binary file; the file tools read and edit text only. "
    "get_file_info shows its size and type."
)

MOVE_EXISTS = (
    "Cannot move {source} to {destination}: the destination already exists. move_file does not replace existing "
    "files on Ubique; move or delete the destination first, or choose another name."
)

EDIT_STRINGS = "edit_block on a text file needs old_string and new_string (the text to find and its replacement)."


# --- reading --------------------------------------------------------------------------------------


@tool("read_file")
async def read_file(call: ToolCall) -> ToolOutput:
    arguments = call.arguments
    path = arguments["path"]
    if arguments.get("isUrl", False):
        return await read_url(call, path)
    fmt = catalog.for_path(path)
    if fmt is not None:
        room = call.budget.response_chars
        return await read_document(call, fmt, FileSource(call, path), arguments, tool="read_file", room=room)
    refuse_arguments(arguments, ("sheet", "range", "options"), ToolInputError(DOCUMENT_ARGUMENTS))
    offset = whole_number("offset", arguments.get("offset", 0))
    length = read_length(call) if offset >= 0 else 0
    page = await read_page(call, path, offset, length)
    return render_read(page, offset=offset, limit=call.budget.response_chars, path=path)


def read_length(call: ToolCall) -> int:
    """length, or the fileReadLineLimit setting; a tail (negative offset) ignores it, as in DC."""
    return whole_number("length", call.arguments.get("length", call.hub.runtime.get("fileReadLineLimit")), minimum=1)


async def read_page(call: ToolCall, path: str, offset: int, length: int) -> Page:
    try:
        reply = await call.client.fs_read_text(call.budget, path=path, offset=offset, length=length)
    except BinaryContent:
        raise FileToolError(BINARY.format(path=path, device=call.client.device.id)) from None
    return parse_page(call.client.device.id, reply)


@tool("read_multiple_files")
async def read_multiple_files(call: ToolCall) -> list[ContentBlock]:
    """Text files are read first; documents then convert within the room the text left them (two at a
    time), and the reply places every file's section in the order asked (files_multi)."""
    paths = call.arguments["paths"]
    if not paths:
        raise ToolInputError("paths must list at least one file.")
    formats = [catalog.for_path(path) for path in paths]
    texts = await read_texts(call, paths, formats)
    converted = await read_documents(call, paths, formats, texts)
    items: list[FileRead | DocumentRead] = [texts.get(i) or converted[i] for i in range(len(paths))]
    return render_multiple(items, call.budget.response_chars)


async def read_texts(call: ToolCall, paths: list[str], formats: list[Format | None]) -> dict[int, FileRead]:
    """The first page of every path that is not a document, by index."""
    length = call.hub.runtime.get("fileReadLineLimit")
    gate = asyncio.Semaphore(MAX_PARALLEL_READS)
    indexes = [i for i, fmt in enumerate(formats) if fmt is None]
    pages = await asyncio.gather(*(read_one(call, paths[i], length, gate) for i in indexes))
    return dict(zip(indexes, pages))


async def read_documents(
    call: ToolCall, paths: list[str], formats: list[Format | None], texts: dict[int, FileRead]
) -> dict[int, DocumentRead]:
    """Every document path converted within the room the text files leave it, by index."""
    limit = call.budget.response_chars
    documents = {i: fmt for i, fmt in enumerate(formats) if fmt is not None}
    demands = {i: demand(fmt, paths[i], limit) for i, fmt in documents.items()}
    rooms = document_rooms([texts.get(i, path) for i, path in enumerate(paths)], demands, limit)
    gate = asyncio.Semaphore(DOCUMENTS_AT_ONCE)
    reads = [read_document_item(call, paths[i], fmt, rooms[i], gate) for i, fmt in documents.items()]
    return dict(zip(documents, await asyncio.gather(*reads)))


async def read_one(call: ToolCall, path: str, length: int, gate: asyncio.Semaphore) -> FileRead:
    try:
        async with gate:
            page = await read_page(call, path, 0, length)
    except PER_FILE_ERRORS as e:
        return FileRead(path, error=str(e))
    return FileRead(path, page=page)


# --- writing --------------------------------------------------------------------------------------


@tool("write_file")
async def write_file(call: ToolCall) -> str:
    path, content = call.arguments["path"], call.arguments["content"]
    mode = call.arguments.get("mode", "rewrite")
    fmt = catalog.for_path(path)
    if fmt is not None:
        return await write_document(call, fmt, path, content, mode)
    reply = await call.client.fs_write(call.budget, path=path, content=content, mode=mode)
    limit = call.hub.runtime.get("fileWriteLineLimit")
    return write_message(path, mode, count_lines(content), int(reply.get("lines") or 0), limit)


@tool("edit_block")
async def edit_block(call: ToolCall) -> str:
    arguments = call.arguments
    path = arguments["file_path"]
    fmt = catalog.for_path(path)
    if fmt is not None:
        return await edit_document(call, fmt, path, arguments)
    refuse_arguments(arguments, ("range", "content", "options"), ToolInputError(EDIT_MODES))
    old, new = edit_strings(arguments)
    expected = whole_number("expected_replacements", arguments.get("expected_replacements", 1), minimum=1)
    reply = await apply_edit(call, path, old, new, expected)
    count = int(reply.get("replacements") or expected)
    return edit_message(path, count, old, new, call.hub.runtime.get("fileWriteLineLimit"))


def edit_strings(arguments: Any) -> tuple[str, str]:
    old, new = arguments.get("old_string"), arguments.get("new_string")
    if old is None or new is None:
        raise ToolInputError(EDIT_STRINGS)
    if old == "":
        raise ToolInputError("old_string must not be empty: it is the exact text to find in the file.")
    return old, new


async def apply_edit(call: ToolCall, path: str, old: str, new: str, expected: int) -> dict[str, Any]:
    limit = call.budget.response_chars
    try:
        return await call.client.fs_edit_text(call.budget, path=path, old=old, new=new, expected=expected)
    except NoMatch as e:
        message = no_match_message(path, parse_near_miss(e.result))
        raise FileToolError(truncate_text(message, limit, "Use a shorter old_string.")) from None
    except CountMismatch as e:
        raise FileToolError(count_mismatch_message(path, expected, found_count(e.result))) from None
    except BinaryContent:
        raise FileToolError(BINARY.format(path=path, device=call.client.device.id)) from None


# --- directories and metadata --------------------------------------------------------------------


@tool("create_directory")
async def create_directory(call: ToolCall) -> str:
    path = call.arguments["path"]
    reply = await call.client.fs_mkdir(call.budget, path=path)
    return f"Successfully created directory {path}" if reply.get("created") else f"Directory {path} already exists"


@tool("list_directory")
async def list_directory(call: ToolCall) -> str:
    path = call.arguments["path"]
    depth = whole_number("depth", call.arguments.get("depth", DEFAULT_DEPTH), minimum=1)
    try:
        reply = await call.client.fs_list(call.budget, path=path, depth=depth)
    except NotFound:
        raise FileToolError(f"[NOT_FOUND] {path} does not exist on device {call.client.device.id}") from None
    text = render_listing(path, reply.get("entries") or [], depth=depth, truncated=bool(reply.get("truncated")))
    return truncate_text(text, call.budget.response_chars, LIST_CONTINUE)


@tool("move_file")
async def move_file(call: ToolCall) -> str:
    source, destination = call.arguments["source"], call.arguments["destination"]
    try:
        await call.client.fs_move(call.budget, source=source, destination=destination)
    except AlreadyExists:
        raise FileToolError(MOVE_EXISTS.format(source=source, destination=destination)) from None
    return f"Successfully moved {source} to {destination}"


@tool("get_file_info")
async def get_file_info(call: ToolCall) -> str:
    path = call.arguments["path"]
    info = await call.client.fs_stat(call.budget, path=path)
    return render_info(info, await document_info(call, path, info))
