"""The document as read_file and edit_block see it (worker side): the main document part and its headers
and footers, each as its pretty-printed view (docx_xml), in one line-numbered stream.

    line 1 ..          word/document.xml, the body: read_file offset=1 starts here
    one line           <!-- word/header1.xml: header (default) -->
    following lines    word/header1.xml's view
    ...                each other header, then each footer, the same way

read_file with a non-zero offset pages this stream, the outline gives the line where each body element
and each header and footer starts, and edit_block searches the body's view first, then the headers' and
footers' views. A separator line is not part of any part, so old_string never matches it.
"""

import re
from dataclasses import dataclass, field

from lxml import etree

from ubique_hub.documents import docx_names as n
from ubique_hub.documents.docx_package import Package, Relationship
from ubique_hub.documents.docx_xml import parse, pretty
from ubique_hub.documents.types import ConversionError

SEPARATOR = "<!-- {name}: {role} -->"
TYPE_NAMES = {"default": "default", "first": "first page", "even": "even pages"}
KIND_ORDER = {"header": 0, "footer": 1}

NOT_WORD = "it is not a Word document: its main part {name} holds <{root}>, not <w:document>"
NO_BODY = "its main part {name} has no <w:body>"


@dataclass
class Part:
    name: str
    kind: str
    """"document", "header" or "footer"."""
    root: etree._Element
    standalone: bool | None
    rels: dict[str, Relationship]
    types: tuple[str, ...] = ()
    """For headers and footers: the section types that use it (default, first, even)."""
    text: str = ""
    """The view (set by load_view; the tree is laid out in place)."""
    first: int = 1
    """Line of the stream where the view starts."""

    @property
    def last(self) -> int:
        return self.first + self.text.count("\n")

    @property
    def role(self) -> str:
        if self.kind == "document":
            return "document body"
        if not self.types:
            return self.kind
        return f"{self.kind} ({', '.join(TYPE_NAMES.get(t, t) for t in self.types)})"


@dataclass
class View:
    package: Package
    parts: list[Part] = field(default_factory=list)

    @property
    def body(self) -> Part:
        return self.parts[0]

    def stream_lines(self) -> list[str]:
        lines = self.body.text.split("\n")
        for part in self.parts[1:]:
            lines.append(SEPARATOR.format(name=part.name, role=part.role))
            lines.extend(part.text.split("\n"))
        return lines


def load_view(package: Package, *, extras: bool = True) -> View:
    """The view of package: its main part, and (extras) its headers and footers."""
    view = View(package, [load_part(package, package.main, "document")])
    check_document(view.body.name, view.body.root)
    if extras:
        types = section_types(view.body.root)
        rels = header_rels(package, view.body)
        view.parts.extend(load_part(package, rel.target, rel.kind, types.get(rel.id, ())) for rel in rels)
    number_lines(view.parts)
    return view


def load_part(package: Package, name: str, kind: str, types: tuple[str, ...] = ()) -> Part:
    name = package.info(name).filename
    root = parse(name, package.read(name))
    rels = {rel.id: rel for rel in package.relationships(name)}
    part = Part(name, kind, root, root.getroottree().docinfo.standalone, rels, types)
    part.text = pretty(root)
    return part


def check_document(name: str, root: etree._Element) -> None:
    """Refuse a main part that is not a Word document with a body."""
    if root.tag not in n.DOCUMENT:
        raise ConversionError(NOT_WORD.format(name=name, root=n.local_name(str(root.tag))))
    if body_of(root) is None:
        raise ConversionError(NO_BODY.format(name=name))


def body_of(root: etree._Element) -> etree._Element | None:
    return next((child for child in root if child.tag in n.BODY), None)


def section_types(root: etree._Element) -> dict[str, tuple[str, ...]]:
    """The section types (default, first, even) that each header or footer relationship id serves."""
    found: dict[str, list[str]] = {}
    for reference in root.iter(*n.HEADER_REFERENCES):
        kinds = found.setdefault(n.attr(reference, n.R_ID) or "", [])
        kind = n.attr(reference, n.W_TYPE) or "default"
        if kind not in kinds:
            kinds.append(kind)
    return {rid: tuple(kinds) for rid, kinds in found.items()}


def header_rels(package: Package, body: Part) -> list[Relationship]:
    """The body's header and footer relationships to parts that exist, one per part: headers first, then
    footers, each in natural order of their names (header2 before header10)."""
    chosen: dict[str, Relationship] = {}
    for rel in body.rels.values():
        if rel.kind in KIND_ORDER and not rel.external and package.has(rel.target):
            chosen.setdefault(rel.target.lower(), rel)
    return sorted(chosen.values(), key=lambda rel: (KIND_ORDER[rel.kind], natural_key(rel.target)))


def natural_key(name: str) -> list[object]:
    return [int(piece) if piece.isdigit() else piece for piece in re.split(r"(\d+)", name.lower())]


def number_lines(parts: list[Part]) -> None:
    """Each part's first line in the stream: the body from line 1, each other part after its separator."""
    line = 1
    for part in parts:
        part.first = line
        line = part.last + 2
