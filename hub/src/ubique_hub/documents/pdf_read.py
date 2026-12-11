"""PDF (.pdf): read_file and read_multiple_files, hub side.

read_file on a PDF (a path, or a URL fetched on the device) returns markdown with page structure: a header
line saying which pages the reply holds, how many the file has and the offset that continues, then
"## Page N" and each page's text, with the embedded images as image content after their page's text and a
page without a text layer (a scan, a drawing) rendered whole. offset and length count pages, 0-based; a
negative offset reads the last -offset pages and ignores length, as for text files. Without length the
reply holds as many pages as fit. Everything fits in the response budget, base64 included; the notes in
the reply say what was left out and which call shows it.

This module checks the arguments, loads the bytes, runs pdf_read_convert.read_pages in the sandbox, checks
what came back (pdf_read_result) and writes the reply (pdf_read_reply); pdf_read_layout is shared with the
converter so both count characters the same way.

write_file and edit_block never change a PDF: write_pdf (a separate tool) creates PDFs and inserts or
deletes pages.
"""

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from ubique_hub.budget import Budget, ContentBlock
from ubique_hub.documents import pdf_read_reply, pdf_read_result
from ubique_hub.documents.formats import Format, ReadRequest
from ubique_hub.documents.sandbox import LIMITS, run_job
from ubique_hub.documents.types import ConversionError
from ubique_hub.files_common import FileToolError, whole_number
from ubique_hub.tools import registered_tools

if TYPE_CHECKING:
    from ubique_hub.documents.transfer import Source
    from ubique_hub.tools import ToolCall

KIND = "PDF"
CONVERTER = "pdf_read_convert.read_pages"

MIN_PAGE_ROOM = 1_000
"""Below this there is no room for a page heading, some text and a note."""
TIME_MARGIN_S = 2.0
"""Converter time kept back for starting the worker, encoding the last image and sending the result."""

NO_ROOM = (
    "The response limit leaves no room to show {name} on device {device}: a PDF needs at least {need:,} characters "
    "here. Read it with read_file on its own, or with fewer files in read_multiple_files."
)


async def read_pdf(call: "ToolCall", source: "Source", request: ReadRequest) -> list[ContentBlock]:
    device = call.client.device.id
    offset, length = page_arguments(request.arguments)
    room = page_room(request.room, source.name, device)
    document = await source.load()
    params = {"offset": offset, "length": length, "room": room, "time_s": conversion_time(call.budget)}
    try:
        converted = await run_job(CONVERTER, {"pdf": document.data}, params, call.budget)
    except ConversionError as e:
        raise FileToolError(f"Cannot read {source.name} on device {device}: {e}") from None
    result = pdf_read_result.parse(converted)
    return pdf_read_reply.blocks(result, source.name, device, request.room)


def page_arguments(arguments: Mapping[str, Any]) -> tuple[int, int | None]:
    """offset and length as pages; length is None when it is not sent, and not read for a tail."""
    offset = whole_number("offset", arguments.get("offset", 0))
    if offset < 0 or arguments.get("length") is None:
        return offset, None
    return offset, whole_number("length", arguments["length"], minimum=1)


def page_room(room: int, name: str, device: str) -> int:
    """The characters the pages may take: room less the header line at its longest."""
    pages = room - pdf_read_reply.header_room(name, device)
    if pages < MIN_PAGE_ROOM:
        need = MIN_PAGE_ROOM + pdf_read_reply.header_room(name, device)
        raise FileToolError(NO_ROOM.format(name=name, device=device, need=need))
    return pages


def conversion_time(budget: Budget) -> float:
    """Seconds the converter may plan for: the call's time left, less the sandbox's reserve and a margin."""
    return max(0.0, budget.remaining_s() - LIMITS.reserve_s - TIME_MARGIN_S)


def write_pdf_note(task: str) -> str:
    """Where Claude should go to do task instead, true whether or not this hub serves write_pdf yet."""
    if "write_pdf" in registered_tools():
        return f"use write_pdf to {task}"
    return f"write_pdf is the tool to {task}, and this hub does not offer it yet"


def write_refusal(tool: str, path: str) -> str:
    return f"{tool} does not create PDF files ({path}): {write_pdf_note('create a PDF from markdown')}."


def edit_refusal(tool: str, path: str) -> str:
    return f"{tool} does not edit PDF files ({path}): {write_pdf_note('insert or delete pages')}."


FORMAT = Format(
    kind=KIND,
    extensions=frozenset({".pdf"}),
    media_types=frozenset({"application/pdf"}),
    read=read_pdf,
    refusals={"write": write_refusal, "edit": edit_refusal},
)
