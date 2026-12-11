"""Excel workbooks (.xlsx, .xlsm), hub side: read_file and read_multiple_files (a JSON 2D array of one
sheet), write_file (a new workbook, or rows appended), edit_block (a range of cells) and get_file_info
(every sheet's size). Legacy .xls is refused for good (catalog.XLS).

This module checks arguments (excel_args), moves bytes (transfer), runs the converters in the sandbox
(excel_convert, which uses openpyxl and lxml there) and builds the replies (excel_reply). It never parses
a workbook itself.

Decisions (see excel_typing, excel_cells and excel_reply for the details):

- A formula cell reads as its cached result, or as "=formula" when the file holds none; options
  {"formulas": true} shows every formula. Dates and times read as ISO 8601 text, errors as their text,
  merged ranges hold their value in the top-left cell, and a sheet's size is its used range: cells with a
  value or a formula, not cells that are only formatted. Text that would be taken for something else when
  written back starts with an apostrophe.
- Written values are typed as if typed into Excel ("=..." a formula, ISO dates, error values, a leading
  apostrophe for text).
- edit_block and write_file's append change the sheet's own XML and, besides it, only xl/workbook.xml
  (the recalculation flag; a new sheet's entry), the calculation chain (xl/calcChain.xml dropped, with its
  relationship and content type), xl/styles.xml when a date needs a date format, and a new sheet's part,
  relationship and content type. Every other part is copied byte for byte, so charts, images, pivot tables
  and macros survive. A change that would break a table header, a pivot table, an array formula or a merged
  range is refused with what is in the way.
- write_file rewrite makes a new workbook. It does not replace a .xlsm that holds macros, or one it cannot
  open to check. A workbook written where the hub found no file is written only if the path is still free.
"""

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import mcp_types as t

from ubique_hub.budget import ContentBlock
from ubique_hub.documents.excel_args import WritePlan, edit_plan, read_plan, write_plan
from ubique_hub.documents.excel_reply import (
    NO_ROOM,
    appended_message,
    check_book,
    check_edit,
    check_info,
    check_read,
    check_written,
    created_message,
    edited_message,
    info_line,
    render_read,
)
from ubique_hub.documents.formats import Format, ReadRequest
from ubique_hub.documents.sandbox import run_job
from ubique_hub.documents.transfer import IF_ABSENT, MAX_DOCUMENT_BYTES, Document, read_document, write_document
from ubique_hub.documents.types import ConversionError, Converted, SandboxError
from ubique_hub.errors import NotFound, PermissionDenied
from ubique_hub.files_common import FileToolError

if TYPE_CHECKING:
    from ubique_hub.documents.transfer import Source
    from ubique_hub.tools import ToolCall

KIND = "Excel"
MULTI_ROOM = 25_000
"""Characters one workbook takes at most in read_multiple_files: a first page, with the way to read on."""
HEADER_RESERVE = 1_000
"""Characters kept for a read reply's lines around the rows, besides three copies of the name. A longer
header (a long sheet list) makes render_read drop rows from the end."""
MIN_ROWS_ROOM = 200

INFO_ERRORS = (FileToolError, ConversionError, SandboxError, NotFound, PermissionDenied)


async def convert(call: "ToolCall", converter: str, inputs: Mapping[str, bytes], params: Mapping[str, Any], failed: str) -> Converted:
    """run_job for one of excel_convert's functions; a ConversionError becomes "<failed>: <reason>"."""
    try:
        return await run_job(f"excel_convert.{converter}", inputs, params, call.budget)
    except ConversionError as e:
        raise FileToolError(f"{failed}: {e}") from None


async def read_excel(call: "ToolCall", source: "Source", request: ReadRequest) -> list[ContentBlock]:
    plan = read_plan(request.arguments, call.hub.runtime.get("fileReadLineLimit"))
    device = call.client.device.id
    rows_room = request.room - HEADER_RESERVE - 3 * len(source.name)
    if rows_room < MIN_ROWS_ROOM:
        need = HEADER_RESERVE + 3 * len(source.name) + MIN_ROWS_ROOM
        raise FileToolError(NO_ROOM.format(name=source.name, device=device, need=need))
    document = await source.load()
    failed = f"Cannot read {source.name} on device {device}"
    converted = await convert(call, "read_sheet", {"book": document.data}, plan.params(rows_room), failed)
    text = render_read(source.name, device, check_read(converted.data), plan, request.room)
    return [t.TextContent(type="text", text=text)]


async def write_excel(call: "ToolCall", path: str, content: str, mode: str) -> str:
    """rewrite: a new workbook. A .xlsx is replaced without being read; a .xlsm is read first and replaced
    only if it holds no macros, and only if it is still what was read. append: rows below each sheet's data,
    new sheets for names the workbook lacks. Where no file was found, the new workbook is written only if the
    path is still free (IF_ABSENT), so a file made in between is never replaced."""
    plan = write_plan(content)
    if mode == "rewrite" and not is_xlsm(path):
        return await create_book(call, path, plan, None, None)
    existing = await existing_book(call, path)
    if existing is None:
        return await create_book(call, path, plan, None, IF_ABSENT)
    if mode == "append":
        return await append_book(call, path, plan, existing)
    return await create_book(call, path, plan, existing, existing.sha256)


async def existing_book(call: "ToolCall", path: str) -> Document | None:
    """The workbook now at path, or None when there is no file."""
    try:
        return await read_document(call, path)
    except NotFound:
        return None


def is_xlsm(path: str) -> bool:
    return path.lower().endswith(".xlsm")


async def create_book(call: "ToolCall", path: str, plan: WritePlan, old: Document | None, if_match: str | None) -> str:
    """A new workbook written over path if path still matches if_match. old: the .xlsm it replaces, which
    the converter checks for macros."""
    inputs = {} if old is None else {"old": old.data}
    params = {"sheets": [[name, rows] for name, rows in plan.sheets], "macro": is_xlsm(path)}
    converted = await convert(call, "create_book", inputs, params, f"Cannot write {path} on device {call.client.device.id}")
    entries, _ = check_written(converted.data, {"written"})
    await save(call, path, converted, if_match)
    return created_message(path, entries, any(has_formula(rows) for _, rows in plan.sheets))


async def append_book(call: "ToolCall", path: str, plan: WritePlan, existing: Document) -> str:
    params = {"sheets": [[name, rows] for name, rows in plan.sheets]}
    failed = f"Cannot change {path} on device {call.client.device.id}"
    converted = await convert(call, "append_rows", {"book": existing.data}, params, failed)
    entries, formulas = check_written(converted.data, {"written", "formulas"})
    await save(call, path, converted, existing.sha256)
    return appended_message(path, entries, formulas)


def has_formula(rows: list[list[Any]]) -> bool:
    return any(isinstance(cell, dict) and "formula" in cell for row in rows for cell in row)


async def edit_excel(call: "ToolCall", path: str, arguments: Mapping[str, Any]) -> str:
    """edit_block range mode: the cells of one range, written in place; the rest of the package is kept."""
    plan = edit_plan(arguments)
    document = await read_document(call, path)
    params = {"sheet": plan.sheet, "top": plan.area.top, "left": plan.area.left, "rows": plan.rows}
    converted = await convert(call, "edit_range", {"book": document.data}, params, f"Cannot change {path} on device {call.client.device.id}")
    sheet, area, formulas, protected = check_edit(converted.data)
    await save(call, path, converted, document.sha256)
    return edited_message(path, sheet, area, formulas, protected)


async def save(call: "ToolCall", path: str, converted: Converted, if_match: str | None) -> None:
    """The converter's workbook, written over path only if path still holds what was read (if_match)."""
    device = call.client.device.id
    book = check_book(converted.files, MAX_DOCUMENT_BYTES, path, device)
    try:
        await write_document(call, path, book, if_match=if_match)
    except NotFound:
        raise FileToolError(f"The folder of {path} does not exist on device {device}; create it with create_directory first.") from None


async def excel_info(call: "ToolCall", path: str, stat: Mapping[str, Any]) -> list[str]:
    """get_file_info's sheets line; a workbook that cannot be read still gets its plain file info."""
    if stat.get("type") != "file":
        return []
    try:
        document = await read_document(call, path)
        converted = await run_job("excel_convert.book_info", {"book": document.data}, {}, call.budget)
        return [info_line(check_info(converted.data))]
    except INFO_ERRORS as e:
        return [f"sheets: not available ({e})"]


FORMAT = Format(
    kind=KIND,
    extensions=frozenset({".xlsx", ".xlsm"}),
    media_types=frozenset(
        {
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/vnd.ms-excel.sheet.macroenabled.12",
        }
    ),
    read=read_excel,
    write=write_excel,
    edit=edit_excel,
    info=excel_info,
    read_options=frozenset({"sheet", "range", "options"}),
    edit_options=frozenset({"range", "content"}),
    multi_room=MULTI_ROOM,
)
