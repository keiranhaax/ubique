"""DOCX replies, hub side: checks of what the docx_convert functions return (the worker parsed a hostile
file, so nothing it sends is trusted until it checks out) and the text Claude reads. Pure functions over
JSON values; nothing here opens a document.
"""

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ubique_hub.budget import truncate_text
from ubique_hub.documents.transfer import MAX_DOCUMENT_BYTES
from ubique_hub.documents.types import Converted, SandboxError
from ubique_hub.files_render import DIFF_KEY, NEAR_MATCH, WRITE_NOTE, count_mismatch_message, edit_message, plural

BAD_RESULT = "The DOCX converter returned an invalid result; nothing was shown or written."
ZIP_MAGIC = b"PK\x03\x04"
SHOWN_PARTS = 3
"""Parts named in an XML page's header line at most (a page can span many small headers)."""
NAME_CHARS = 120
"""Characters of a part name or an application name shown at most (both come from the document)."""

GUIDE = (
    "Each entry: [body index] L<line where its XML starts> (paragraph style) text. read_file with offset=<line> "
    "shows the document's XML from that line; edit_block edits that XML."
)
HEADERS_TITLE = "Headers and footers (edit_block looks in them when old_string is not in the body):"
NOT_FOUND = (
    "Search content not found in {path}: old_string is not in the XML of its body, headers or footers. Read the "
    "XML with read_file (offset=1, or the L line the outline gives) and copy the text exactly, indentation included."
)
FOREIGN = (
    "write_file did not replace {path} on device {device}: it is a DOCX made by {made_by}, and rewriting it from "
    "markdown would lose what markdown cannot hold (styles, tables, images, headers and footers). To change it, "
    "use edit_block on its XML (read_file with offset=1 shows it); to add paragraphs at its end, use write_file "
    "with mode='append'; to replace it anyway, move it aside with move_file first, or write to a new path."
)
NO_STYLES = (
    " The document has no styles part, so the headings use the style ids Heading1 to Heading3 and look like "
    "normal text until the document defines those styles."
)


# --- checking results ------------------------------------------------------------------------------------


def is_int(value: Any) -> bool:
    return type(value) is int


def is_str(value: Any) -> bool:
    return type(value) is str


def is_bool(value: Any) -> bool:
    return type(value) is bool


def is_number(value: Any) -> bool:
    return type(value) in (int, float)


def optional_int(value: Any) -> bool:
    return value is None or type(value) is int


def list_of(check: Callable[[Any], bool]) -> Callable[[Any], bool]:
    return lambda value: type(value) is list and all(check(item) for item in value)


def row(*checks: Callable[[Any], bool]) -> Callable[[Any], bool]:
    return lambda value: type(value) is list and len(value) == len(checks) and all(map(lambda c, v: c(v), checks, value))


def one_of(*allowed: str) -> Callable[[Any], bool]:
    return lambda value: value in allowed


Spec = Mapping[str, Callable[[Any], bool]]

PARTS = list_of(row(is_str, is_str, is_int, is_int))
OUTLINE: Spec = {
    "elements": is_int,
    "paragraphs": is_int,
    "empty": is_int,
    "tables": is_int,
    "images": is_int,
    "entries": list_of(row(is_int, is_str)),
    "next": optional_int,
    "headers": list_of(is_str),
    "lines": is_int,
    "parts": PARTS,
}
PAGE: Spec = {"total": is_int, "start": is_int, "lines": list_of(is_str), "cut": is_bool, "parts": PARTS}
NEAR: Spec = {"part": is_str, "line": is_int, "similarity": is_number, "found": is_str, "diff": is_str}
EDIT: Mapping[str, Spec] = {
    "edited": {"status": is_str, "replacements": is_int, "where": one_of("body", "headers"), "parts": list_of(is_str)},
    "count_mismatch": {"status": is_str, "found": is_int, "where": one_of("body", "headers")},
    "no_match": {"status": is_str, "near": lambda value: value is None or matches(value, NEAR)},
}
WRITE: Spec = {
    "status": one_of("created", "replaced", "appended", "foreign"),
    "paragraphs": is_int,
    "headings": is_int,
    "total": is_int,
    "application": is_str,
    "styles_missing": is_bool,
}


def matches(data: Any, spec: Spec) -> bool:
    return isinstance(data, dict) and set(data) == set(spec) and all(spec[key](data[key]) for key in spec)


def checked(data: Any, spec: Spec | None) -> dict[str, Any]:
    if spec is None or not matches(data, spec):
        raise SandboxError(BAD_RESULT)
    return data


def docx_file(converted: Converted) -> bytes | None:
    """The document a converter wrote, checked: a ZIP package within the hub's write cap, or None."""
    files = dict(converted.files)
    data = files.pop("docx", None)
    if files or not (data is None or valid_package(data)):
        raise SandboxError(BAD_RESULT)
    return data


def valid_package(data: Any) -> bool:
    return isinstance(data, bytes) and data.startswith(ZIP_MAGIC) and len(data) <= MAX_DOCUMENT_BYTES


def check_edit(converted: Converted) -> tuple[dict[str, Any], bytes | None]:
    """The edit result and the changed document: a document exactly when the status is "edited"."""
    data = converted.data
    spec = EDIT.get(data.get("status")) if isinstance(data, dict) else None
    result, document = checked(data, spec), docx_file(converted)
    if (result["status"] == "edited") != (document is not None):
        raise SandboxError(BAD_RESULT)
    return result, document


def check_write(converted: Converted) -> tuple[dict[str, Any], bytes | None]:
    """The write result and the new document: none when foreign, or when nothing was appended."""
    result, document = checked(converted.data, WRITE), docx_file(converted)
    expected = result["status"] != "foreign" and (result["status"] != "appended" or result["paragraphs"] > 0)
    if expected != (document is not None):
        raise SandboxError(BAD_RESULT)
    return result, document


# --- the outline ------------------------------------------------------------------------------------------


def short(name: str, limit: int = NAME_CHARS) -> str:
    return name if len(name) <= limit else name[: limit - 3] + "..."


def kinds(parts: Sequence[Sequence[Any]]) -> str:
    """"1 header, 2 footers" from the parts list ("no headers or footers")."""
    headers = sum(1 for part in parts[1:] if str(part[1]).startswith("header"))
    footers = len(parts) - 1 - headers
    if not headers and not footers:
        return "no headers or footers"
    return f"{plural(headers, 'header')}, {plural(footers, 'footer')}"


def outline_head(name: str, device: str, result: Mapping[str, Any], start: int) -> str:
    counts = ", ".join(plural(result[key], word) for key, word in (("paragraphs", "paragraph"), ("tables", "table"), ("images", "image")))
    head = f"[DOCX {name} on device {device}: {plural(result['elements'], 'body element')} ({counts}); {kinds(result['parts'])}."
    return head + (f" Outline from body element {start}.]" if start else "]")


def outline_notes(result: Mapping[str, Any], room: int) -> list[str]:
    notes = []
    if result["empty"]:
        notes.append(f"{plural(result['empty'], 'empty paragraph')} {'is' if result['empty'] == 1 else 'are'} not listed.")
    notes.append(f"The XML has {result['lines']:,} lines.")
    left = len(result["parts"]) - 1 - len(result["headers"])
    if result["next"] is None and left:
        first = result["parts"][-left][2]
        notes.append(f"{left} more headers and footers did not fit; their XML starts at line {first} (read_file offset={first}).")
    if result["next"] is not None:
        last = result["entries"][-1][0]
        notes.append(
            f"Stopped at this reply's limit of {room:,} characters after body element {last}. "
            f'Call read_file with offset=0 and options={{"from": {result["next"]}}} to continue.'
        )
    return notes


def render_outline(name: str, device: str, result: Mapping[str, Any], start: int, room: int) -> str:
    entries = [text for _, text in result["entries"]] or ["(nothing with text from here)"]
    lines = [outline_head(name, device, result, start), GUIDE, "", *entries]
    if result["headers"]:
        lines += ["", HEADERS_TITLE, *result["headers"]]
    text = "\n".join([*lines, "", " ".join(outline_notes(result, room))])
    return truncate_text(text, room, 'Call read_file with offset=0 and options={"from": N} for body element N.')


# --- XML pages --------------------------------------------------------------------------------------------


def parts_note(parts: Sequence[Sequence[Any]], first: int, last: int) -> str:
    """" Lines 1-355: word/document.xml, document body; ..." for the parts the shown lines touch."""
    touched = [part for part in parts if part[2] <= last and part[3] >= first]
    shown = [f"{part[2]}-{part[3]}: {short(part[0])}, {short(part[1], 40)}" for part in touched[:SHOWN_PARTS]]
    more = f"; and {plural(len(touched) - SHOWN_PARTS, 'more part')}" if len(touched) > SHOWN_PARTS else ""
    return f" Lines {'; '.join(shown)}{more}." if shown else ""


def forward_head(page: Mapping[str, Any], prefix: str, end: int) -> str:
    total = page["total"]
    where = f"{prefix}lines {page['start']}-{end} of {total:,}"
    if end < total:
        return f"{where}, {total - end:,} remaining. Call read_file with offset={end + 1} to continue."
    return f"{where} (the end)."


def tail_head(page: Mapping[str, Any], prefix: str, end: int, asked: int) -> str:
    start, total, shown = page["start"], page["total"], len(page["lines"])
    head = f"{prefix}last {plural(shown, 'line')} ({start}-{end} of {total:,})."
    first = max(1, total - asked + 1)
    if first < start:
        head += f" Lines {first}-{start - 1} did not fit in the response limit: read them with offset={first} and length={start - first}."
    return head


def cut_note(page: Mapping[str, Any], tail: bool) -> str:
    if not page["cut"]:
        return ""
    side = "last" if tail else "first"
    return (
        f" Line {page['start']} is longer than the response limit, so only its {side} {len(page['lines'][0]):,} characters "
        "are shown; edit_block needs only a unique part of it as old_string."
    )


def render_page(name: str, device: str, page: Mapping[str, Any], offset: int, length: int, room: int) -> str:
    prefix = f"[XML of DOCX {name} on device {device}: "
    if not page["lines"]:
        return (
            f"{prefix}no lines to show. Offset {offset} is past the end of the XML, which has {page['total']:,} lines; "
            "offset=1 reads from the start and offset=-20 shows the last 20 lines.]"
        )
    end = page["start"] + len(page["lines"]) - 1
    tail = offset < 0
    head = tail_head(page, prefix, end, length) if tail else forward_head(page, prefix, end)
    text = head + cut_note(page, tail) + parts_note(page["parts"], page["start"], end) + "]\n" + "\n".join(page["lines"])
    if not tail and end < page["total"] and len(page["lines"]) < length:
        text += f"\n\n[Stopped at the response limit of {room:,} characters. Call read_file with offset={end + 1} to continue.]"
    return truncate_text(text, room, f"Call read_file with offset={page['start']} and a smaller length.")


# --- edit_block -------------------------------------------------------------------------------------------


def names(parts: Sequence[str]) -> str:
    shown = [short(part) for part in parts]
    return shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + " and " + shown[-1]


def edited_message(path: str, result: Mapping[str, Any], old: str, new: str, limit: int) -> str:
    text = edit_message(path, result["replacements"], old, new, limit)
    if result["where"] != "headers":
        return text
    first, gap, rest = text.partition("\n\n")
    return f"{first} (in {names(result['parts'])}: old_string is not in the body){gap}{rest}"


def edit_failure(path: str, expected: int, result: Mapping[str, Any]) -> str:
    """Why nothing was changed: a count mismatch, or no match (with the closest text, if any)."""
    if result["status"] == "count_mismatch":
        text = count_mismatch_message(path, expected, result["found"])
        if result["where"] == "headers":
            text += f"\n\nold_string is not in the body; the {result['found']} matches are in its headers and footers."
        return text
    return no_match_message(path, result["near"])


def no_match_message(path: str, near: Mapping[str, Any] | None) -> str:
    if near is None:
        return NOT_FOUND.format(path=path)
    line, percent = near["line"], round(near["similarity"] * 100)
    where = f"in {short(near['part'])}, starting at line {line} of the XML (read_file offset={line})"
    if near["similarity"] >= NEAR_MATCH:
        return (
            f"Exact match not found in {path}, but found similar text with {percent}% similarity {where}.\n\n"
            f"Differences:\n{near['diff']}\n\n{DIFF_KEY}\n\nText in the XML:\n{near['found']}"
        )
    return (
        f"Search content not found in {path}. The closest text, {where}, is only {percent}% similar, below the "
        f"{round(NEAR_MATCH * 100)}% threshold:\n\n{near['diff']}\n\n{DIFF_KEY}"
    )


# --- write_file -------------------------------------------------------------------------------------------


def foreign_message(path: str, device: str, application: str) -> str:
    made_by = short(application) if application else "another program (its properties name none)"
    return FOREIGN.format(path=path, device=device, made_by=made_by)


def paragraph_summary(result: Mapping[str, Any]) -> str:
    count, headings = result["paragraphs"], result["headings"]
    if not count:
        return "no paragraphs: content has no lines with text"
    which = "no headings" if not headings else "1 of them a heading" if headings == 1 else f"{headings} of them headings"
    return f"{plural(count, 'paragraph')}, {which}"


def appended_message(path: str, result: Mapping[str, Any]) -> str:
    headings = f" ({plural(result['headings'], 'heading')})" if result["headings"] else ""
    text = f"Successfully appended {plural(result['paragraphs'], 'paragraph')}{headings} to {path}; its body now has {plural(result['total'], 'paragraph')}"
    return text + ("." + NO_STYLES if result["styles_missing"] else "")


def written_message(path: str, result: Mapping[str, Any], lines: int, limit: int) -> str:
    status = result["status"]
    if status == "appended":
        text = appended_message(path, result)
    elif status == "replaced":
        text = f"Successfully rewrote {path}, a DOCX Ubique wrote earlier ({paragraph_summary(result)})"
    else:
        text = f"Successfully wrote {path} as a new DOCX ({paragraph_summary(result)})"
    return text + ("\n\n" + WRITE_NOTE.format(lines=lines, limit=limit) if lines > limit else "")
