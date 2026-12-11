"""Messages for the file tools that change things or describe them: write_file, edit_block,
list_directory and get_file_info. Pure functions over the agent's replies.
"""

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ubique_hub.files_common import count_lines

NEAR_MATCH = 0.7
"""Similarity from which a near miss is reported as a close match, as in DC."""

MAX_LIST_DEPTH = 10
"""The agent's own depth cap for list_directory."""

WRITE_NOTE = (
    "Performance note: this write had {lines} lines, more than fileWriteLineLimit ({limit}). It was written in "
    "full. For long files, chunks of about 25-30 lines are faster: mode='rewrite' for the first chunk, then "
    "mode='append' for the rest."
)

EDIT_NOTE = (
    "WARNING: the {which} has {lines} lines, more than fileWriteLineLimit ({limit}). Smaller, focused edits are "
    "easier to verify; consider splitting this into several edit_block calls."
)

DIFF_KEY = (
    "In the diff, {-text-} is in old_string but not in the file, and {+text+} is in the file but not in "
    "old_string. Use the exact text from the file as old_string."
)

LIST_CONTINUE = "To see the rest, list a subdirectory or use a smaller depth."

DEPTH_NOTE = f"[NOTE] depth is capped at {MAX_LIST_DEPTH}; list a subdirectory to go deeper"

ENTRIES_NOTE = "[NOTE] the device stopped listing at its entry limit; list a subdirectory or use a smaller depth"

INFO_FIELDS = (
    "path",
    "type",
    "size",
    "created",
    "modified",
    "permissions",
    "text",
    "lineCount",
    "lastLine",
    "appendPosition",
)


def plural(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


def write_message(path: str, mode: str, lines: int, total: int, limit: int) -> str:
    if mode == "append":
        text = f"Successfully appended to {path} ({lines} lines; the file now has {total} lines)"
    else:
        text = f"Successfully wrote to {path} ({lines} lines)"
    if lines > limit:
        text += "\n\n" + WRITE_NOTE.format(lines=lines, limit=limit)
    return text


def edit_message(path: str, count: int, old: str, new: str, limit: int) -> str:
    text = f"Successfully applied {plural(count, 'edit')} to {path}"
    search, replacement = count_lines(old), count_lines(new)
    if max(search, replacement) > limit:
        which, lines = ("search text", search) if search >= replacement else ("replacement text", replacement)
        text += "\n\n" + EDIT_NOTE.format(which=which, lines=lines, limit=limit)
    return text


def count_mismatch_message(path: str, expected: int, found: Any) -> str:
    return (
        f"Expected {plural(expected, 'occurrence')} of old_string but found {found} in {path}; nothing was changed. "
        f"To replace all {found}, set expected_replacements to {found}. To replace one, add surrounding lines to "
        "old_string so it matches only once."
    )


def found_count(result: Any) -> Any:
    """The match count the agent sent with a count_mismatch error."""
    return result.get("found", "a different number") if isinstance(result, Mapping) else "a different number"


@dataclass(frozen=True)
class NearMiss:
    line: int
    """1-based line where the closest text starts."""
    similarity: float
    found: str
    diff: str


def parse_near_miss(result: Any) -> NearMiss | None:
    """The near miss the agent sent with a no_match error, if any."""
    near = result.get("nearMiss") if isinstance(result, Mapping) else None
    if not isinstance(near, Mapping):
        return None
    return NearMiss(
        line=int(near.get("line", 0)),
        similarity=float(near.get("similarity", 0)),
        found=str(near.get("found", "")),
        diff=str(near.get("diff", "")),
    )


def no_match_message(path: str, near: NearMiss | None) -> str:
    if near is None:
        return (
            f"Search content not found in {path}. "
            "Read the file with read_file and copy the text exactly, including whitespace."
        )
    where = f"starting at line {near.line} (read_file offset={near.line - 1})"
    percent = round(near.similarity * 100)
    if near.similarity >= NEAR_MATCH:
        return (
            f"Exact match not found in {path}, but found similar text with {percent}% similarity {where}.\n\n"
            f"Differences:\n{near.diff}\n\n{DIFF_KEY}\n\nText in the file:\n{near.found}"
        )
    return (
        f"Search content not found in {path}. The closest text, {where}, is only {percent}% similar, below the "
        f"{round(NEAR_MATCH * 100)}% threshold:\n\n{near.diff}\n\n{DIFF_KEY}"
    )


def listing_line(root: str, entry: Mapping[str, Any]) -> str:
    """One entry: [KIND] relative/path, with the note for WARNING entries. The root itself has no
    relative path (an unreadable root shows as [DENIED] root)."""
    line = f"[{entry.get('kind')}] {entry.get('path') or root}"
    note = entry.get("note")
    return f"{line}: {note}" if note else line


def render_listing(root: str, entries: Iterable[Mapping[str, Any]], *, depth: int, truncated: bool) -> str:
    lines = [listing_line(root, entry) for entry in entries] or ["(empty directory)"]
    if depth > MAX_LIST_DEPTH:
        lines.append(DEPTH_NOTE)
    if truncated:
        lines.append(ENTRIES_NOTE)
    return "\n".join(lines)


def info_value(key: str, info: Mapping[str, Any]) -> str:
    value = info[key]
    if key == "permissions":
        return f"{info.get('mode')} ({value})"
    return json.dumps(value) if isinstance(value, bool) else str(value)


def render_info(info: Mapping[str, Any], extra: Sequence[str] = ()) -> str:
    """get_file_info's text: one "key: value" line per fact the agent reported, in a fixed order, then
    the lines a document format added (Excel's sheets)."""
    lines = [f"{key}: {info_value(key, info)}" for key in INFO_FIELDS if info.get(key) is not None]
    return "\n".join([*lines, *extra])
