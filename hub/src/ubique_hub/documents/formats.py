"""Document formats as the file tools see them: what a Format is, the handler signatures, and the
refusals. The table of formats is catalog.py; each format lives in its own module (images.py,
pdf_read.py, excel.py, docx.py) and exports one FORMAT.

A Format covers some file extensions and HTTP media types and offers some of four operations, each a
hub-side coroutine that runs in the hub process (it moves bytes and formats text; the parsing happens in
a converter inside the sandbox, see sandbox.run_job):

    read   read_file (a path or isUrl) and read_multiple_files: ReadHandler(call, source, request)
    write  write_file:                                              WriteHandler(call, path, content, mode)
    edit   edit_block:                                              EditHandler(call, path, arguments)
    info   get_file_info, extra "key: value" lines:                 InfoHandler(call, path, stat)

An operation set to None is refused with the format's own message from `refusals` (images are never
written with text, PDFs are written with write_pdf, .xls is never supported) or a plain "does not
support".

read_file's sheet, range and options and edit_block's range, content and options are checked here, by
the format that receives them: `read_options` and `edit_options` name the ones it uses, and any other
one sent is an error that says it does not apply to this kind of file.
"""

from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from ubique_hub.budget import ContentBlock
from ubique_hub.errors import HubError, ToolInputError

if TYPE_CHECKING:
    from ubique_hub.documents.transfer import Source
    from ubique_hub.tools import ToolCall

READ_OPTIONS = ("sheet", "range", "options")
"""read_file parameters that only some formats use."""

EDIT_OPTIONS = ("range", "content", "options")
"""edit_block parameters that only some formats use: Excel takes range and content (range mode); no
format takes options, which the reference schema has, so it is refused by name."""


class UnsupportedFormat(HubError):
    """A document format, or an operation on it, that Ubique does not offer."""


@dataclass(frozen=True)
class ReadRequest:
    """What a read handler is asked for."""

    tool: str
    """"read_file" or "read_multiple_files", for messages."""
    arguments: Mapping[str, Any]
    """read_file's arguments (path, isUrl, offset, length, sheet, range, options as sent, no defaults
    filled in). Empty for read_multiple_files, which has no per-file arguments."""
    room: int
    """Characters the handler's blocks may take in all, base64 included: the whole response budget for
    read_file, this file's share for read_multiple_files."""


ReadHandler = Callable[["ToolCall", "Source", ReadRequest], Awaitable[list[ContentBlock]]]
WriteHandler = Callable[["ToolCall", str, str, str], Awaitable[str]]
"""(call, path, content, mode) -> the message for Claude. mode is "rewrite" or "append"."""
EditHandler = Callable[["ToolCall", str, Mapping[str, Any]], Awaitable[str]]
"""(call, file_path, edit_block's arguments) -> the message for Claude."""
InfoHandler = Callable[["ToolCall", str, Mapping[str, Any]], Awaitable[list[str]]]
"""(call, path, the agent's fs/stat reply) -> extra "key: value" lines for get_file_info."""

Refusal = str | Callable[[str, str], str]
"""A message with {tool}, {path} and {kind} placeholders, or a function of (tool, path)."""


@dataclass(frozen=True)
class Format:
    kind: str
    """The name Claude sees: "image", "PDF", "DOCX", "Excel", ".xls"."""
    extensions: frozenset[str]
    """Lower-case file suffixes with the dot, e.g. {".xlsx", ".xlsm"}."""
    media_types: frozenset[str] = frozenset()
    """Lower-case HTTP media types (no parameters) that name this format for isUrl reads."""
    read: ReadHandler | None = None
    write: WriteHandler | None = None
    edit: EditHandler | None = None
    info: InfoHandler | None = None
    read_options: frozenset[str] = frozenset()
    """Which of READ_OPTIONS read_file accepts for this format."""
    edit_options: frozenset[str] = frozenset()
    """Which of EDIT_OPTIONS edit_block accepts for this format."""
    refusals: Mapping[str, Refusal] = field(default_factory=dict)
    """Messages for the operations set to None, by name ("read", "write", "edit")."""
    multi_room: int | None = None
    """The most characters one file of this format wants in read_multiple_files; None: whatever its
    share of the budget is."""


def handler(fmt: Format, op: str, tool: str, path: str) -> Any:
    """The format's handler for op ("read", "write", "edit"), or raise its refusal."""
    found = getattr(fmt, op)
    if found is None:
        raise refusal(fmt, op, tool, path)
    return found


def refusal(fmt: Format, op: str, tool: str, path: str) -> UnsupportedFormat:
    message = fmt.refusals.get(op, "{tool} does not support {kind} files ({path}).")
    if callable(message):
        return UnsupportedFormat(message(tool, path))
    return UnsupportedFormat(message.format(tool=tool, path=path, kind=fmt.kind))


def check_options(fmt: Format, op: str, tool: str, arguments: Mapping[str, Any], path: str) -> None:
    """Raise ToolInputError when arguments hold a format-specific parameter of op ("read": READ_OPTIONS,
    "edit": EDIT_OPTIONS) that this format does not use."""
    names, allowed = (READ_OPTIONS, fmt.read_options) if op == "read" else (EDIT_OPTIONS, fmt.edit_options)
    sent = [name for name in names if name in arguments and name not in allowed]
    if not sent:
        return
    which = f"{sent[0]} parameter does" if len(sent) == 1 else f"{', '.join(sent[:-1])} and {sent[-1]} parameters do"
    raise ToolInputError(f"{tool}'s {which} not apply to {fmt.kind} files ({path}).")


def suffix(path: str) -> str:
    """The lower-case suffix of a path or URL path, with its dot ("" when there is none)."""
    return PurePosixPath(path).suffix.lower()


def media_type(content_type: str) -> str:
    """An HTTP Content-Type without its parameters, lower-case."""
    return content_type.split(";", 1)[0].strip().lower()


def index_formats(formats: Iterable[Format], keys: Callable[[Format], Iterable[str]]) -> dict[str, Format]:
    """Map every key (extension or media type) to its format; a key claimed twice is a programming error."""
    table: dict[str, Format] = {}
    for fmt in formats:
        for key in keys(fmt):
            if key in table:
                raise ValueError(f"{key} is claimed by {table[key].kind} and {fmt.kind}")
            table[key] = fmt
    return table
