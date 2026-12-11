"""Word documents (.docx), hub side: read_file and read_multiple_files (an outline, or the document's XML
paged by lines), edit_block (find and replace in that XML) and write_file (a new document from markdown
headings and lines, or paragraphs appended).

This module checks arguments, moves bytes (transfer), runs the converters in the sandbox (docx_convert,
which uses zipfile and lxml there) and builds the replies (docx_reply). It never parses a document.

Decisions (the docx_* worker modules have the details):

- read_file with offset 0 (the default) shows the outline: every body element with text, by body index,
  with the line where its XML starts and its paragraph style; tables with their cells, pictures as their
  relationship id, part and alt text; headers and footers after the body. A long outline stops inside the
  response limit and continues with options={"from": N}, the next body index.
- Any other offset reads the XML: offset=1 is line 1 (not 0 as for text files), a negative offset reads
  the last lines. The XML is the body's part pretty-printed, then each header and footer behind a comment
  line naming it. The printing is stable, so text copied from it matches in edit_block.
- edit_block counts old_string in the body's XML; only when the body has none does it count (and edit) all
  headers and footers together. The result must still be well-formed, and only the changed parts differ in
  the package written back with ifMatch.
- write_file creates a new document when the path is free. mode='append' adds paragraphs to the end of any
  DOCX's body. A rewrite replaces only a DOCX that Ubique made (docProps/app.xml says Application Ubique);
  any other is refused, since rewriting it from markdown would lose everything else in it.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import mcp_types as t

from ubique_hub.budget import ContentBlock
from ubique_hub.documents.docx_markdown import bad_character
from ubique_hub.documents.docx_reply import (
    OUTLINE,
    PAGE,
    check_edit,
    check_write,
    checked,
    edit_failure,
    edited_message,
    foreign_message,
    render_outline,
    render_page,
    written_message,
)
from ubique_hub.documents.formats import Format, ReadRequest
from ubique_hub.documents.sandbox import run_job
from ubique_hub.documents.transfer import IF_ABSENT, MAX_DOCUMENT_BYTES, Document, read_document, write_document
from ubique_hub.documents.types import ConversionError, Converted
from ubique_hub.errors import NotFound, ToolInputError
from ubique_hub.files_common import FileToolError, count_lines, whole_number

if TYPE_CHECKING:
    from ubique_hub.documents.transfer import Source
    from ubique_hub.tools import ToolCall

KIND = "DOCX"
MULTI_ROOM = 25_000
"""Characters one DOCX takes at most in read_multiple_files: the start of its outline."""
OUTLINE_RESERVE = 1_000
"""Characters an outline reply keeps for its lines around the entries, besides the name and device id."""
PAGE_RESERVE = 1_100
"""The same for an XML page: its header line names up to three parts."""
MIN_CONTENT = 200

NO_ROOM = (
    "The response limit leaves no room to show {name} on device {device}: a DOCX needs at least {need:,} "
    "characters here. Read it with read_file on its own, or with fewer files in read_multiple_files."
)
OPTION_KEYS = (
    "read_file's options for a DOCX take only from: options={{\"from\": N}} continues the outline at body "
    "element N. Not: {sent}."
)
FROM_WITH_OFFSET = (
    "options.from continues the outline (offset=0); offset={offset} reads the XML instead. Send one or the other."
)
PAST_THE_BODY = (
    "options.from={start} is past the end of the body of {name} on device {device}, which has {elements} "
    "(indexes 0 to {last})."
)
EDIT_STRINGS = (
    "edit_block on a DOCX file needs old_string and new_string: the exact text to find in the document's XML "
    "(read_file with offset=1 shows it) and its replacement."
)
EMPTY_OLD = "old_string must not be empty: it is the exact text to find in the document's XML."
BAD_CHARACTER = (
    "{what} has a character a DOCX cannot hold (U+{code:04X}) on line {line}: XML allows tabs, line breaks and "
    "printable characters only. Remove it and try again."
)
UNUSABLE = "{path} on device {device} already exists and write_file cannot use it"


async def convert(call: "ToolCall", converter: str, inputs: Mapping[str, bytes], params: Mapping[str, Any], failed: str) -> Converted:
    """run_job for one of docx_convert's functions; a ConversionError becomes "<failed>: <reason>"."""
    try:
        return await run_job(f"docx_convert.{converter}", inputs, params, call.budget)
    except ConversionError as e:
        raise FileToolError(f"{failed}: {e}") from None


# --- read_file -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ReadPlan:
    offset: int
    """0: the outline; positive: XML from that line (1-based); negative: the last -offset lines."""
    length: int
    """XML lines asked for (for a tail, -offset)."""
    start: int
    """The outline's first body index (options.from)."""

    @property
    def converter(self) -> str:
        return "outline" if self.offset == 0 else "xml_page"

    @property
    def reserve(self) -> int:
        return OUTLINE_RESERVE if self.offset == 0 else PAGE_RESERVE

    def params(self, max_chars: int) -> dict[str, int]:
        if self.offset == 0:
            return {"start": self.start, "max_chars": max_chars}
        return {"offset": self.offset, "length": self.length, "max_chars": max_chars}


def read_plan(arguments: Mapping[str, Any], line_limit: int) -> ReadPlan:
    offset = whole_number("offset", arguments.get("offset", 0))
    start = outline_start(arguments.get("options"), offset)
    if offset > 0:
        return ReadPlan(offset, whole_number("length", arguments.get("length", line_limit), minimum=1), start)
    return ReadPlan(offset, -offset, start)


def outline_start(options: Any, offset: int) -> int:
    """options.from: the body index the outline starts at (0 when not sent)."""
    if options is None:
        return 0
    if not isinstance(options, Mapping) or set(options) - {"from"}:
        sent = ", ".join(sorted(map(str, options))) if isinstance(options, Mapping) else repr(options)
        raise ToolInputError(OPTION_KEYS.format(sent=sent))
    value = options.get("from", 0)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolInputError(f"options.from must be a whole number (a body index from the outline), not {value!r}")
    start = whole_number("options.from", value, minimum=0)
    if start and offset:
        raise ToolInputError(FROM_WITH_OFFSET.format(offset=offset))
    return start


def content_room(plan: ReadPlan, room: int, name: str, device: str) -> int:
    """Characters the outline entries or XML lines may take in a reply of room characters."""
    overhead = plan.reserve + len(name) + len(device)
    if room - overhead < MIN_CONTENT:
        raise FileToolError(NO_ROOM.format(name=name, device=device, need=overhead + MIN_CONTENT))
    return room - overhead


def render_read(name: str, device: str, plan: ReadPlan, data: Any, room: int) -> str:
    if plan.offset:
        return render_page(name, device, checked(data, PAGE), plan.offset, plan.length, room)
    result = checked(data, OUTLINE)
    if plan.start and plan.start >= result["elements"]:
        elements = result["elements"]
        body = f"{elements} body element" + ("" if elements == 1 else "s")
        raise FileToolError(PAST_THE_BODY.format(start=plan.start, name=name, device=device, elements=body, last=elements - 1))
    return render_outline(name, device, result, plan.start, room)


async def read_docx(call: "ToolCall", source: "Source", request: ReadRequest) -> list[ContentBlock]:
    plan = read_plan(request.arguments, call.hub.runtime.get("fileReadLineLimit"))
    device = call.client.device.id
    max_chars = content_room(plan, request.room, source.name, device)
    document = await source.load()
    failed = f"Cannot read {source.name} on device {device}"
    converted = await convert(call, plan.converter, {"docx": document.data}, plan.params(max_chars), failed)
    text = render_read(source.name, device, plan, converted.data, request.room)
    return [t.TextContent(type="text", text=text)]


# --- edit_block -----------------------------------------------------------------------------------------


def refuse_bad_characters(what: str, text: str) -> None:
    found = bad_character(text)
    if found is not None:
        raise ToolInputError(BAD_CHARACTER.format(what=what, code=found[0], line=found[1]))


def edit_plan(arguments: Mapping[str, Any]) -> tuple[str, str, int]:
    old, new = arguments.get("old_string"), arguments.get("new_string")
    if old is None or new is None:
        raise ToolInputError(EDIT_STRINGS)
    if old == "":
        raise ToolInputError(EMPTY_OLD)
    expected = whole_number("expected_replacements", arguments.get("expected_replacements", 1), minimum=1)
    refuse_bad_characters("new_string", new)
    return old, new, expected


async def edit_docx(call: "ToolCall", path: str, arguments: Mapping[str, Any]) -> str:
    old, new, expected = edit_plan(arguments)
    document = await read_document(call, path)
    params = {"old": old, "new": new, "expected": expected, "max_bytes": MAX_DOCUMENT_BYTES}
    failed = f"Cannot edit {path} on device {call.client.device.id}"
    result, changed = check_edit(await convert(call, "edit", {"docx": document.data}, params, failed))
    if changed is None:
        raise FileToolError(edit_failure(path, expected, result))
    await write_document(call, path, changed, if_match=document.sha256)
    return edited_message(path, result, old, new, call.hub.runtime.get("fileWriteLineLimit"))


# --- write_file -----------------------------------------------------------------------------------------


async def existing_document(call: "ToolCall", path: str) -> Document | None:
    try:
        return await read_document(call, path)
    except NotFound:
        return None


async def write_docx(call: "ToolCall", path: str, content: str, mode: str) -> str:
    refuse_bad_characters("content", content)
    device = call.client.device.id
    existing = await existing_document(call, path)
    inputs = {"docx": existing.data} if existing else {}
    failed = UNUSABLE.format(path=path, device=device) if existing else f"Cannot write {path} on device {device}"
    created = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    params = {"content": content, "mode": mode, "created": created, "max_bytes": MAX_DOCUMENT_BYTES}
    result, data = check_write(await convert(call, "write", inputs, params, failed))
    if result["status"] == "foreign":
        raise FileToolError(foreign_message(path, device, result["application"]))
    if data is None:
        return f"Nothing appended to {path}: content has no lines with text."
    await write_document(call, path, data, if_match=existing.sha256 if existing else IF_ABSENT)
    return written_message(path, result, count_lines(content), call.hub.runtime.get("fileWriteLineLimit"))


FORMAT = Format(
    kind=KIND,
    extensions=frozenset({".docx"}),
    media_types=frozenset({"application/vnd.openxmlformats-officedocument.wordprocessingml.document"}),
    read=read_docx,
    write=write_docx,
    edit=edit_docx,
    read_options=frozenset({"options"}),
    multi_room=MULTI_ROOM,
)
