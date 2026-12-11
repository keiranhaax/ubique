"""The DOCX outline (worker side): what read_file shows for a DOCX with offset 0.

One entry per text-bearing element of the body, with its body index, the line where its XML starts in
the view (read_file offset=L shows it) and, for a paragraph, its style id:

    [0] L3 (Title) Quarterly Report
    [4] L40 Revenue grew 12% in the third quarter.
    [6] L95 table, 3 rows x 2 columns:
        | Region | Revenue |
    [7] L180 [image rId8 word/media/image1.png "Test card"]
    [15] L402 content control: Signed: ________

Text is the document's: text runs, tabs, line breaks (shown as a new indented line), inserted text but not
deleted text, field results but not field codes. Pictures appear as their relationship id, part and alt
text; shapes, drawings and SVG twins do not, except a text box's text. Word stores a text box twice (a
DrawingML shape and a VML fallback in mc:AlternateContent): only the first choice is read. Empty
paragraphs and the section properties are counted, not listed. Headers and footers follow the body.
"""

from lxml import etree

from ubique_hub.documents import docx_names as n
from ubique_hub.documents.docx_package import Relationship
from ubique_hub.documents.docx_view import View, body_of
from ubique_hub.documents.docx_xml import child_lines

CONTINUATION = "\n    "
LABELS = {"sdt": "content control", "customXml": "custom XML"}


def plural(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


def indent(text: str) -> str:
    return text.replace("\n", CONTINUATION)


def flatten(text: str) -> str:
    return text.replace("\n", " / ")


INLINE_MARKS = {**dict.fromkeys(n.TAB, "\t"), **dict.fromkeys(n.BREAK, "\n"), **dict.fromkeys(n.NO_BREAK_HYPHEN, "-")}
"""What a tab, a line break or a non-breaking hyphen element stands for in the text."""


def first_choice(alternate: etree._Element) -> etree._Element | None:
    """The first branch of mc:AlternateContent (mc:Choice, else mc:Fallback)."""
    return next((child for child in alternate if isinstance(child.tag, str)), None)


def elements(parent: etree._Element | None) -> list[etree._Element]:
    """parent's child elements, without comments and processing instructions (none for None)."""
    return [] if parent is None else [child for child in parent if isinstance(child.tag, str)]


class Walker:
    """Text of paragraphs, tables and other blocks of one part, counting the pictures it meets."""

    def __init__(self, rels: dict[str, Relationship]):
        self.rels = rels
        self.images = 0

    def paragraph(self, paragraph: etree._Element) -> str:
        out: list[str] = []
        self.inline(paragraph, out)
        return "".join(out)

    def inline(self, element: etree._Element | None, out: list[str]) -> None:
        for child in elements(element):
            self.inline_child(child, out)

    def inline_child(self, child: etree._Element, out: list[str]) -> None:
        tag = child.tag
        if tag in n.T:
            out.append(child.text or "")
        elif tag in INLINE_MARKS:
            out.append(INLINE_MARKS[tag])
        elif tag in n.OBJECTS:
            self.objects(child, out, "")
        elif tag in n.ALTERNATE:
            self.inline(first_choice(child), out)
        else:
            self.inline(child, out)

    def objects(self, element: etree._Element | None, out: list[str], alt: str) -> None:
        """Pictures and text boxes inside a drawing, VML picture or embedded object."""
        for child in elements(element):
            tag = child.tag
            if tag in n.ALTERNATE:
                self.objects(first_choice(child), out, alt)
            elif tag in n.FRAMES:
                self.objects(child, out, frame_alt(child))
            elif tag in n.BLIP or tag in n.IMAGE_DATA:
                out.append(self.picture(child, alt))
            elif tag in n.TEXT_BOX:
                out.append(f"[text box: {flatten(self.block(child))}]")
            else:
                self.objects(child, out, alt)

    def picture(self, element: etree._Element, alt: str) -> str:
        if element.tag in n.BLIP:
            rid = n.attr(element, n.R_EMBED) or n.attr(element, n.R_LINK)
        else:
            rid, alt = n.attr(element, n.R_ID), n.attr(element, n.O_TITLE) or alt
        return self.image(rid or "", alt)

    def image(self, rid: str, alt: str) -> str:
        self.images += 1
        rel = self.rels.get(rid)
        word = "linked image" if rel is not None and rel.external else "image"
        where = rel.target if rel is not None else "(missing)"
        quoted = f' "{alt}"' if alt else ""
        return f"[{word} {rid or '?'} {where}{quoted}]"

    def block(self, container: etree._Element) -> str:
        """The text of the paragraphs and tables in container, one paragraph per line."""
        texts: list[str] = []
        self.blocks(container, texts)
        return "\n".join(text for text in texts if text.strip())

    def blocks(self, container: etree._Element | None, texts: list[str]) -> None:
        for child in elements(container):
            tag = child.tag
            if tag in n.P:
                texts.append(self.paragraph(child))
            elif tag in n.TBL:
                texts.append(" / ".join(" | ".join(row) for row in self.table_rows(child)))
            elif tag in n.ALTERNATE:
                self.blocks(first_choice(child), texts)
            else:
                self.blocks(child, texts)

    def table_rows(self, table: etree._Element) -> list[list[str]]:
        return [[self.cell(cell) for cell in children_in(row, n.TC)] for row in children_in(table, n.TR)]

    def cell(self, cell: etree._Element) -> str:
        return flatten(self.block(cell)).replace("|", "\\|")


def children_in(element: etree._Element, tags: frozenset[str]) -> list[etree._Element]:
    """element's children with one of tags, looking through wrappers (content controls, custom XML,
    mc:AlternateContent's first choice) but not into the matches themselves."""
    found: list[etree._Element] = []
    for child in element:
        if not isinstance(child.tag, str):
            continue
        if child.tag in tags:
            found.append(child)
        elif child.tag in n.ALTERNATE:
            choice = first_choice(child)
            found.extend(children_in(choice, tags) if choice is not None else [])
        else:
            found.extend(children_in(child, tags))
    return found


def frame_alt(frame: etree._Element) -> str:
    """A picture's alt text: its wp:docPr description, else its title."""
    properties = next((child for child in frame if child.tag in n.DRAWING_PROPERTIES), None)
    if properties is None:
        return ""
    return properties.get("descr") or properties.get("title") or ""


def paragraph_style(paragraph: etree._Element) -> str:
    for properties in paragraph:
        if properties.tag in n.PARAGRAPH_PROPERTIES:
            style = next((child for child in properties if child.tag in n.PARAGRAPH_STYLE), None)
            return (n.attr(style, n.W_VAL) or "") if style is not None else ""
    return ""


def table_columns(table: etree._Element, rows: list[list[str]]) -> int:
    grid = next((child for child in table if child.tag in n.TABLE_GRID), None)
    columns = sum(1 for child in grid if child.tag in n.GRID_COLUMN) if grid is not None else 0
    return columns or max((len(row) for row in rows), default=0)


class Outline:
    """The entries of one body, from a start index, until max_chars characters."""

    def __init__(self, walker: Walker, start: int, max_chars: int):
        self.walker = walker
        self.start, self.max_chars = start, max_chars
        self.entries: list[list[object]] = []
        self.used = -1
        self.next: int | None = None
        self.counts = {"paragraphs": 0, "empty": 0, "tables": 0}

    def add(self, index: int, line: int, element: etree._Element) -> None:
        text = self.entry(f"[{index}] L{line} ", element)
        if text is None or index < self.start or self.next is not None:
            return
        if self.entries and self.used + len(text) + 1 > self.max_chars:
            self.next = index
            return
        self.entries.append([index, text[: self.max_chars + 1]])
        self.used += len(text) + 1

    def entry(self, prefix: str, element: etree._Element) -> str | None:
        tag = element.tag
        if not isinstance(tag, str) or tag in n.SECTION:
            return None
        if tag in n.P:
            return self.paragraph(prefix, element)
        if tag in n.TBL:
            return self.table(prefix, element)
        text = self.walker.block(element)
        label = LABELS.get(n.local_name(tag), n.local_name(tag))
        return f"{prefix}{label}: {indent(text)}" if text.strip() else None

    def paragraph(self, prefix: str, element: etree._Element) -> str | None:
        self.counts["paragraphs"] += 1
        text = self.walker.paragraph(element)
        if not text.strip():
            self.counts["empty"] += 1
            return None
        style = paragraph_style(element)
        return prefix + (f"({style}) " if style else "") + indent(text)

    def table(self, prefix: str, element: etree._Element) -> str:
        self.counts["tables"] += 1
        rows = self.walker.table_rows(element)
        head = f"{prefix}table, {plural(len(rows), 'row')} x {plural(table_columns(element, rows), 'column')}:"
        return "\n".join([head, *(f"    | {' | '.join(row)} |" for row in rows)])


def outline(view: View, start: int, max_chars: int) -> dict[str, object]:
    """The outline from body index start, its entries stopping before max_chars characters."""
    root = view.body.root
    body = body_of(root)
    assert body is not None  # load_view checked it
    position = list(root).index(body)
    body_line = child_lines(root, 1, count=position + 1)[-1]
    walker = Walker(view.body.rels)
    listing = Outline(walker, start, max_chars)
    for index, (element, line) in enumerate(zip(body, child_lines(body, body_line))):
        listing.add(index, line, element)
    headers = header_lines(view, max_chars - listing.used - 1) if listing.next is None else []
    return {
        "elements": len(body),
        **listing.counts,
        "images": walker.images,
        "entries": listing.entries,
        "next": listing.next,
        "headers": headers,
        "lines": view.parts[-1].last,
        "parts": part_list(view),
    }


def part_list(view: View) -> list[list[object]]:
    """[name, role, first line, last line] of every part in the view, the body first."""
    return [[part.name, part.role, part.first, part.last] for part in view.parts]


def header_lines(view: View, room: int) -> list[str]:
    """One line per header and footer (the line where its XML starts, what it is, and its text), as many
    as fit in room characters joined by newlines."""
    lines: list[str] = []
    used = -1
    for part in view.parts[1:]:
        text = Walker(part.rels).block(part.root)
        line = f"L{part.first} {part.role} {part.name}: " + (indent(text) if text.strip() else "(no text)")
        used += len(line) + 1
        if used > room:
            break
        lines.append(line)
    return lines
