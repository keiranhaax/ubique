"""Text pages: fitting the lines the agent returned into the response budget, with headers that tell
Claude where it is in the file and footers that name the call that continues.

Formats (offsets are 0-based line numbers, as in read_file):

    [Reading 3 lines from line 2 (total: 10 lines, 5 remaining)]
    [Reading last 3 lines (total: 10 lines)]
    [Stopped at the response limit of 100,000 characters. Call read_file with offset=998 to continue.]
    [Stopped at the device's limit of 4 MiB for one read. Call read_file with offset=7 to continue.]

read_file pages by whole lines only, so a line too long for the response is cut, and its note gives a
shell command that shows more of it. A page that fits is shown whole; a cut page keeps room for the
longest notes it can get.
"""

import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ubique_hub.errors import AgentProtocolError

DEVICE_TEXT_LIMIT = "4 MiB"
"""The agent's cap on the text of one read_text reply (maxTextBytes in agent/internal/fsops). A reply that
reached it says truncated: true."""

MIN_SLICE = 1000
"""Characters a suggested command prints when the response had no room for any of the line."""

SECTION_GAP = 2
"""The blank line between read_multiple_files sections."""


@dataclass(frozen=True)
class Page:
    """One /v1/fs/read_text reply: content holds lines_read lines joined by newlines."""

    content: str
    start_line: int
    lines_read: int
    total_lines: int
    truncated: bool = False
    """The agent stopped at its 4 MiB limit: before the next line for a range read (lines_read is 0 when
    the first line alone is over it), or by cutting the start of the content for a tail."""

    @property
    def lines(self) -> list[str]:
        return self.content.split("\n") if self.lines_read else []


def parse_page(device_id: str, reply: Mapping[str, Any]) -> Page:
    try:
        return Page(
            str(reply["content"]),
            int(reply["startLine"]),
            int(reply["linesRead"]),
            int(reply["totalLines"]),
            bool(reply.get("truncated")),
        )
    except (KeyError, TypeError, ValueError):
        raise AgentProtocolError(device_id, "the read_text reply is missing fields") from None


@dataclass(frozen=True)
class Fitted:
    lines: list[str]
    """The lines kept, in file order."""
    partial: bool
    """No whole line fit, so one line was cut to the room."""


def fit(lines: Sequence[str], room: int, *, keep_end: bool = False) -> Fitted:
    """The whole lines from the start (or the end) whose newline-joined length fits in room characters.
    When not even one line fits, that line cut to room characters."""
    ordered = list(reversed(lines)) if keep_end else list(lines)
    count = count_fitting(ordered, room)
    partial = count == 0 and bool(ordered) and room > 0
    kept = [cut_line(ordered[0], room, keep_end)] if partial else ordered[:count]
    return Fitted(kept[::-1] if keep_end else kept, partial)


def count_fitting(lines: Sequence[str], room: int) -> int:
    """How many leading lines fit in room characters once joined with newlines."""
    used = -1
    for count, line in enumerate(lines):
        used += len(line) + 1
        if used > room:
            return count
    return len(lines)


def cut_line(line: str, room: int, keep_end: bool) -> str:
    return line[len(line) - room :] if keep_end else line[:room]


# --- notes about long lines -------------------------------------------------------------------------


def line_command(path: str, line: int, first: int, count: int) -> str:
    """A shell command printing count characters (MIN_SLICE when count is not positive) of a 0-based line,
    after its first characters."""
    count = count if count > 0 else MIN_SLICE
    return f"sed -n '{line + 1}p' {shlex.quote(path)} | cut -c{first + 1}-{first + count}"


def no_paging(command: str) -> str:
    return (
        "read_file cannot page within a line, so the rest of it cannot be read with offset and length; to see "
        f"it, run a command on the device with start_process, for example: {command}."
    )


def cut_line_note(line: int, which: str, room: int, limit: int) -> str:
    return (
        f"Line {line} does not fit in this response (limit {limit:,} characters); only its {which} {room:,} "
        "characters are shown."
    )


# --- reading forward from an offset ---------------------------------------------------------------


def range_header(page: Page, shown: int) -> str:
    offset, total = page.start_line, page.total_lines
    if offset > 0 and offset >= total:
        return (
            f"[Offset {offset} is past the end of the file, which has {total} lines. "
            "Use a smaller offset, or a negative offset such as -20 to read the last lines.]"
        )
    where = "from start" if offset == 0 else f"from line {offset}"
    return f"[Reading {shown} lines {where} (total: {total} lines, {max(0, total - offset - shown)} remaining)]"


def partial_footer(start: int, room: int, limit: int, reader: str, path: str) -> str:
    return (
        f"[{cut_line_note(start, 'first', room, limit)} {no_paging(line_command(path, start, room, room))} "
        f"Call {reader} with offset={start + 1} to continue after this line.]"
    )


def cut_footer(next_offset: int, limit: int, reader: str) -> str:
    return (
        f"[Stopped at the response limit of {limit:,} characters. "
        f"Call {reader} with offset={next_offset} to continue.]"
    )


def device_footer(page: Page, next_offset: int, room: int, reader: str, path: str) -> str:
    """The note for a read the agent stopped at its own size limit (the hub kept every line it sent)."""
    start = page.start_line
    if page.lines_read:
        return (
            f"[Stopped at the device's limit of {DEVICE_TEXT_LIMIT} for one read. "
            f"Call {reader} with offset={next_offset} to continue.]"
        )
    return (
        f"[Line {start} is longer than the device's limit of {DEVICE_TEXT_LIMIT} for one read, so read_file "
        f"cannot show any of it. To see it, run a command on the device with start_process, for example: "
        f"{line_command(path, start, 0, room)}. Call {reader} with offset={start + 1} to continue after this line.]"
    )


def range_footer(page: Page, fitted: Fitted, room: int, limit: int, reader: str, path: str) -> str:
    next_offset = page.start_line + len(fitted.lines)
    if fitted.partial:
        return partial_footer(page.start_line, room, limit, reader, path)
    if len(fitted.lines) < page.lines_read:
        return cut_footer(next_offset, limit, reader)
    return device_footer(page, next_offset, room, reader, path) if page.truncated else ""


def render_range(page: Page, *, room: int, limit: int, reader: str, path: str) -> list[str]:
    """Header, content and footer (empty parts left out) for a read of path from page.start_line forward.
    reader names the call that continues, e.g. "read_file" or "read_file on /path"."""
    fitted = fit(page.lines, room)
    parts = [
        range_header(page, len(fitted.lines)),
        "\n".join(fitted.lines),
        range_footer(page, fitted, room, limit, reader, path),
    ]
    return [part for part in parts if part]


def range_notes(page: Page, limit: int, reader: str, path: str, *, partial: bool) -> int:
    """The most characters a cut range page's header, footer and separators take; partial counts the note
    of a cut line, the longest."""
    after = page.start_line + page.lines_read
    footers = [cut_footer(after, limit, reader), device_footer(page, after, limit, reader, path)]
    if partial:
        footers.append(partial_footer(page.start_line, limit, limit, reader, path))
    header = max(len(range_header(page, 0)), len(range_header(page, page.lines_read)))
    return header + max(map(len, footers)) + 4


def range_room(page: Page, space: int, limit: int, reader: str, path: str) -> int:
    """Room for the content of a range page that must fit in space characters: all of it when the whole
    page fits, else what the notes leave (the cut-line note only when the first line cannot fit)."""
    whole = "\n\n".join(render_range(page, room=len(page.content), limit=limit, reader=reader, path=path))
    if len(whole) <= space:
        return len(page.content)
    room = space - range_notes(page, limit, reader, path, partial=False)
    if not page.lines or len(page.lines[0]) <= room:
        return room
    return space - range_notes(page, limit, reader, path, partial=True)


# --- reading the last lines -----------------------------------------------------------------------


def tail_header(page: Page, kept: int) -> str:
    return f"[Reading last {kept} lines (total: {page.total_lines} lines)]"


def long_tail_note(line: int, room: int, limit: int, path: str) -> str:
    return f"{cut_line_note(line, 'last', room, limit)} {no_paging(line_command(path, line, 0, room))}"


def kept_note(kept: int, requested: int, limit: int) -> str:
    return f"The response limit of {limit:,} characters kept only the last {kept} of the {requested} requested lines."


def earlier_note(start: int, earlier: int) -> str:
    return f" Read the earlier lines with offset={start}, length={earlier}."


def tail_footer(page: Page, fitted: Fitted, room: int, limit: int, path: str) -> str:
    """The note for a tail the response limit cut. An agent cut (truncated) always falls inside it: the
    agent keeps the last 4 MiB, at least 1,048,576 characters, far more than a response budget holds, so
    fit keeps only whole lines after the partial one the agent left (or cuts a lone last line itself)."""
    kept = len(fitted.lines)
    if fitted.partial:
        note = long_tail_note(page.total_lines - 1, room, limit, path)
    elif kept < page.lines_read:
        note = kept_note(kept, page.lines_read, limit)
    else:
        return ""
    earlier = page.lines_read - kept
    return f"[{note}{earlier_note(page.start_line, earlier) if earlier else ''}]"


def render_tail(page: Page, *, room: int, limit: int, path: str) -> list[str]:
    """Header, content and footer for a negative-offset read of path; a budget cut keeps the last lines."""
    fitted = fit(page.lines, room, keep_end=True)
    parts = [
        tail_header(page, len(fitted.lines)),
        "\n".join(fitted.lines),
        tail_footer(page, fitted, room, limit, path),
    ]
    return [part for part in parts if part]


def tail_room(page: Page, space: int, limit: int, path: str) -> int:
    """Room for the content of a tail that must fit in space characters."""
    whole = "\n\n".join(render_tail(page, room=len(page.content), limit=limit, path=path))
    if len(whole) <= space:
        return len(page.content)
    n = page.lines_read
    note = max(len(long_tail_note(page.total_lines - 1, limit, limit, path)), len(kept_note(n, n, limit)))
    return space - (len(tail_header(page, n)) + note + len(earlier_note(page.start_line, n)) + 2 + 4)


def render_read(page: Page, *, offset: int, limit: int, path: str) -> str:
    """read_file's text for a page of path, within limit characters."""
    if offset < 0:
        return "\n\n".join(render_tail(page, room=tail_room(page, limit, limit, path), limit=limit, path=path))
    room = range_room(page, limit, limit, "read_file", path)
    return "\n\n".join(render_range(page, room=room, limit=limit, reader="read_file", path=path))


# --- read_multiple_files --------------------------------------------------------------------------


def share(sizes: Sequence[int], total: int) -> list[int]:
    """Split total characters across items of these sizes: smaller items get all they need, and what is
    left is split evenly among the larger ones."""
    allowances = [0] * len(sizes)
    left = max(0, total)
    order = sorted(range(len(sizes)), key=lambda i: sizes[i])
    for position, index in enumerate(order):
        allowances[index] = min(sizes[index], left // (len(order) - position))
        left -= allowances[index]
    return allowances


@dataclass(frozen=True)
class FileRead:
    """One file of read_multiple_files: its first page, or the error that stopped it."""

    path: str
    page: Page | None = None
    error: str = ""

    @property
    def title(self) -> str:
        return f"--- {self.path} ---"

    @property
    def reader(self) -> str:
        return f"read_file on {self.path}"

    @property
    def size(self) -> int:
        return len(self.page.content) if self.page else 0


def render_section(item: FileRead, room: int, limit: int) -> str:
    if item.page is None:
        return f"{item.title}\nError: {item.error}"
    parts = render_range(item.page, room=room, limit=limit, reader=item.reader, path=item.path)
    return "\n".join([item.title, *parts])


def section_room(item: FileRead, allowance: int, whole: int, limit: int) -> int:
    """Content room for item's section within allowance characters (title and gap included); whole is
    what the section takes shown in full."""
    if item.page is None or allowance >= whole:
        return item.size
    space = allowance - len(item.title) - 1 - SECTION_GAP
    return range_room(item.page, space, limit, item.reader, item.path)


def summary_line(total: int, failed: int) -> str:
    """read_multiple_files' first line."""
    return f"Read {total - failed} of {total} files" + (f"; {failed} failed." if failed else ".")


def section_whole(item: FileRead, limit: int) -> int:
    """Characters item's section takes shown in full, with the gap before the next one."""
    return len(render_section(item, item.size, limit)) + SECTION_GAP


def text_sections(items: Sequence[FileRead], space: int, limit: int) -> list[str]:
    """One section per text file, in order, together within space characters: each file gets an even
    share, and small files leave theirs to the rest (files_multi places them among the documents)."""
    wholes = [section_whole(item, limit) for item in items]
    allowances = share(wholes, space)
    rooms = [section_room(*args, limit) for args in zip(items, allowances, wholes)]
    return [render_section(item, room, limit) for item, room in zip(items, rooms)]
