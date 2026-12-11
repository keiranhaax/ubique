"""edit_block on a DOCX (worker side): find and replace in the pretty-printed XML (docx_view), the way
the agent edits a text file.

old_string is counted in the body's view. If it is there, the count must equal expected_replacements; if
it is not, it is counted in all headers' and footers' views together, and the same rule applies there.
Nothing matched anywhere: the closest text (docx_nearmiss) across the body, then the headers and footers,
with its line in the view. A changed part must parse again (well-formed, the same root element, and for
the document still a <w:body>), loses only the view's layout whitespace, and is the only part repacked
differently; if any check fails nothing is written.
"""

from dataclasses import dataclass, field

from lxml import etree

from ubique_hub.documents.docx_nearmiss import find_near_miss
from ubique_hub.documents.docx_view import Part, View, body_of
from ubique_hub.documents.docx_xml import parse_view, strip_layout, to_bytes
from ubique_hub.documents.types import ConversionError

ROOT_CHANGED = "after this edit {name} would have {new} as its root element instead of {old}, so nothing was written"
BODY_GONE = "after this edit {name} would have no <w:body>, so nothing was written"


@dataclass
class EditResult:
    data: dict
    changed: dict[str, bytes] = field(default_factory=dict)


def apply_edit(view: View, old: str, new: str, expected: int) -> EditResult:
    found = view.body.text.count(old)
    if found:
        return replace([view.body], old, new, expected, found, "body")
    counts = [(part, part.text.count(old)) for part in view.parts[1:]]
    total = sum(count for _, count in counts)
    if total:
        return replace([part for part, count in counts if count], old, new, expected, total, "headers")
    return EditResult({"status": "no_match", "near": near_miss(view, old)})


def replace(parts: list[Part], old: str, new: str, expected: int, found: int, where: str) -> EditResult:
    if found != expected:
        return EditResult({"status": "count_mismatch", "found": found, "where": where})
    changed = {part.name: rewrite(part, part.text.replace(old, new)) for part in parts}
    return EditResult({"status": "edited", "replacements": found, "where": where, "parts": list(changed)}, changed)


def rewrite(part: Part, text: str) -> bytes:
    """The bytes of part for its edited view, after checking it is still that kind of part."""
    root = parse_view(part.name, text)
    if root.tag != part.root.tag:
        raise ConversionError(ROOT_CHANGED.format(name=part.name, new=shown_tag(root), old=shown_tag(part.root)))
    if part.kind == "document" and body_of(root) is None:
        raise ConversionError(BODY_GONE.format(name=part.name))
    return to_bytes(strip_layout(root), part.standalone)


def shown_tag(element: etree._Element) -> str:
    local = etree.QName(element).localname
    return f"<{element.prefix}:{local}>" if element.prefix else f"<{local}>"


def near_miss(view: View, old: str) -> dict | None:
    """The closest text to old in any part, the body winning ties, with its line in the stream."""
    best = None
    for part in view.parts:
        found = find_near_miss(part.text, old)
        if found is not None and (best is None or found.similarity > best[1].similarity):
            best = (part, found)
    if best is None:
        return None
    part, found = best
    return {
        "part": part.name,
        "line": part.first + found.line - 1,
        "similarity": found.similarity,
        "found": found.found,
        "diff": found.diff,
    }
