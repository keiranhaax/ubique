"""The DOCX converters. They run only inside the sandbox worker (docx.py calls them by name through
sandbox.run_job), so this module and the docx_* modules it uses may import lxml and open the user's file
with zipfile; the hub process imports none of them.

    outline(inputs={"docx"}, params={"start", "max_chars"})              read_file, offset 0
    xml_page(inputs={"docx"}, params={"offset", "length", "max_chars"})  read_file, offset != 0
    edit(inputs={"docx"}, params={"old", "new", "expected", "max_bytes"})  edit_block
    write(inputs={} or {"docx"}, params={"content", "mode", "created", "max_bytes"})  write_file

Every expected failure (not a DOCX, damaged, encrypted, a bomb, a DOCTYPE) is a ConversionError whose
message starts with "it" or "its" and never quotes the document; docx.py adds the file name.
"""

from collections.abc import Mapping
from typing import Any

from ubique_hub.documents import docx_new
from ubique_hub.documents.docx_edit import apply_edit
from ubique_hub.documents.docx_markdown import paragraphs
from ubique_hub.documents.docx_outline import outline as build_outline
from ubique_hub.documents.docx_outline import part_list
from ubique_hub.documents.docx_package import open_package
from ubique_hub.documents.docx_view import load_view
from ubique_hub.documents.types import Converted


def outline(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    view = load_view(open_package(inputs["docx"]))
    return Converted(build_outline(view, int(params["start"]), int(params["max_chars"])))


def xml_page(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """Lines of the view: from line offset (1-based) at most length of them, or the last -offset lines;
    either way stopping before max_chars characters. A first line that alone is longer is cut to
    max_chars + 1 characters, on the side that is shown, and "cut" says so."""
    view = load_view(open_package(inputs["docx"]))
    lines = view.stream_lines()
    offset, length, max_chars = int(params["offset"]), int(params["length"]), int(params["max_chars"])
    if offset > 0:
        chosen, cut = cap(lines[offset - 1 : offset - 1 + length], max_chars)
        start = offset
    else:
        chosen, cut = cap(lines[max(0, len(lines) + offset) :][::-1], max_chars, from_end=True)
        chosen.reverse()
        start = len(lines) - len(chosen) + 1
    return Converted({"total": len(lines), "start": start, "lines": chosen, "cut": cut, "parts": part_list(view)})


def cap(lines: list[str], max_chars: int, *, from_end: bool = False) -> tuple[list[str], bool]:
    """The leading lines that fit in max_chars characters joined by newlines, and whether the first one
    alone was too long and is cut to max_chars + 1 characters (the end of it when from_end)."""
    kept: list[str] = []
    used = -1
    for line in lines:
        used += len(line) + 1
        if used > max_chars:
            if kept:
                break
            return [line[-(max_chars + 1) :] if from_end else line[: max_chars + 1]], True
        kept.append(line)
    return kept, False


def edit(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """data: {"status": "edited", "replacements", "parts"} with files {"docx"}, or {"status":
    "count_mismatch", "found", "where"}, or {"status": "no_match", "near": {...} or None}."""
    package = open_package(inputs["docx"])
    result = apply_edit(load_view(package), str(params["old"]), str(params["new"]), int(params["expected"]))
    if not result.changed:
        return Converted(result.data)
    return Converted(result.data, {"docx": package.repack(result.changed, max_bytes=int(params["max_bytes"]))})


def write(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """data: {"status": "created" | "replaced" | "appended" | "foreign", "paragraphs", "headings", "total",
    "application", "styles_missing"}, with files {"docx"} unless foreign or nothing was appended."""
    found = paragraphs(str(params["content"]))
    return docx_new.write(inputs.get("docx"), found, str(params["mode"]), str(params["created"]), int(params["max_bytes"]))
