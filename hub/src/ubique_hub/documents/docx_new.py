"""write_file for DOCX (worker side): new packages, paragraphs appended to an existing one, and the check
that a document about to be rewritten is one Ubique wrote.

A new package has the parts a word processor needs and nothing it does not: [Content_Types].xml, the
package and document relationships, word/document.xml, word/styles.xml (Normal and Heading 1 to 3, with
outline levels so they show in the navigation pane), docProps/core.xml (created and modified times) and
docProps/app.xml, whose Application is "Ubique". That mark is what lets write_file rewrite a document it
made (a chunked write, or a redo) and refuse one made anywhere else.

Appending adds the paragraphs at the end of the body, before its final section properties, using the
document's own heading styles found by their built-in names ("heading 1"), so a document whose style ids
are localised keeps its look. A heading level with no style is added to word/styles.xml; a document with no
styles part gets the style ids Heading1-3 and the reply says they will look like normal text. Every other
part is kept byte for byte.
"""

import io
import zipfile
from collections.abc import Sequence
from datetime import UTC, datetime

from lxml import etree

from ubique_hub.documents import docx_names as n
from ubique_hub.documents.docx_package import Package, open_package
from ubique_hub.documents.docx_view import body_of, check_document
from ubique_hub.documents.docx_xml import XML_SPACE, parse, to_bytes
from ubique_hub.documents.types import ConversionError, Converted

UBIQUE = "Ubique"
W = n.W_NS[0]
R = n.R_NS[0]
DECLARATION = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n'
OFFICE = "application/vnd.openxmlformats-officedocument"
RELS_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
DOC_RELS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

CONTENT_TYPES = (
    DECLARATION + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    f'<Override PartName="/word/document.xml" ContentType="{OFFICE}.wordprocessingml.document.main+xml"/>'
    f'<Override PartName="/word/styles.xml" ContentType="{OFFICE}.wordprocessingml.styles+xml"/>'
    '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
    f'<Override PartName="/docProps/app.xml" ContentType="{OFFICE}.extended-properties+xml"/>'
    "</Types>"
)
PACKAGE_RELS = (
    DECLARATION + f'<Relationships xmlns="{RELS_NS}">'
    f'<Relationship Id="rId1" Type="{DOC_RELS}/officeDocument" Target="word/document.xml"/>'
    '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
    f'<Relationship Id="rId3" Type="{DOC_RELS}/extended-properties" Target="docProps/app.xml"/>'
    "</Relationships>"
)
DOCUMENT_RELS = (
    DECLARATION + f'<Relationships xmlns="{RELS_NS}"><Relationship Id="rId1" Type="{DOC_RELS}/styles" Target="styles.xml"/></Relationships>'
)
CORE = (
    DECLARATION + '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
    'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
    'xmlns:dcmitype="http://purl.org/dc/dcmitype/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
    '<dcterms:created xsi:type="dcterms:W3CDTF">{stamp}</dcterms:created>'
    '<dcterms:modified xsi:type="dcterms:W3CDTF">{stamp}</dcterms:modified></cp:coreProperties>'
)
APP = (
    DECLARATION + '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" '
    f'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"><Application>{UBIQUE}</Application></Properties>'
)
HEADING_SIZES = {1: 32, 2: 26, 3: 24}
"""Half-points: 16, 13 and 12 pt, as Word's built-in headings."""
HEADING_BEFORE = {1: 240, 2: 40, 3: 40}
DEFAULT_IDS = {1: "Heading1", 2: "Heading2", 3: "Heading3"}
TOO_LARGE_NEW = (
    "the new document would be {size:,} bytes, more than the {limit:,} the hub writes back; "
    "split the content into several documents"
)


def write(existing: bytes | None, paragraphs: Sequence[tuple[int, str]], mode: str, created: str, max_bytes: int) -> Converted:
    """write_file's conversion: create (no existing file), append, or rewrite a document Ubique wrote."""
    if existing is None:
        return fresh("created", paragraphs, created, max_bytes)
    package = open_package(existing)
    if mode == "append":
        return append(package, paragraphs, max_bytes)
    made_by = application(package)
    if made_by != UBIQUE:
        return Converted(result("foreign", (), 0, made_by))
    return fresh("replaced", paragraphs, created, max_bytes)


def fresh(status: str, paragraphs: Sequence[tuple[int, str]], created: str, max_bytes: int) -> Converted:
    """A new document holding paragraphs, refused when it would be over max_bytes."""
    data = new_document(paragraphs, created)
    if len(data) > max_bytes:
        raise ConversionError(TOO_LARGE_NEW.format(size=len(data), limit=max_bytes))
    return written(status, data, paragraphs, len(paragraphs))


def result(status: str, paragraphs: Sequence[tuple[int, str]], total: int, made_by: str = UBIQUE, missing: bool = False) -> dict:
    return {
        "status": status,
        "paragraphs": len(paragraphs),
        "headings": sum(1 for level, _ in paragraphs if level),
        "total": total,
        "application": made_by,
        "styles_missing": missing,
    }


def written(status: str, data: bytes, paragraphs: Sequence[tuple[int, str]], total: int, missing: bool = False) -> Converted:
    return Converted(result(status, paragraphs, total, missing=missing), {"docx": data})


def related_part(package: Package, source: str, kind: str) -> str | None:
    """The stored name of the part that source's relationship of kind points to ("" is the package
    itself), when there is one and the package holds it."""
    for rel in package.relationships(source):
        if rel.kind == kind and not rel.external and package.has(rel.target):
            return package.info(rel.target).filename
    return None


def application(package: Package) -> str:
    """docProps/app.xml's Application: the program that last saved the document ("" if none)."""
    name = related_part(package, "", "extended-properties")
    return "" if name is None else application_name(parse(name, package.read(name)))


def application_name(properties: etree._Element) -> str:
    found = next((child for child in properties if isinstance(child.tag, str) and n.local_name(child.tag) == "Application"), None)
    return "" if found is None else (found.text or "").strip()


# --- elements ----------------------------------------------------------------------------------------------


def sub(parent: etree._Element, ns: str, local: str, **attributes: object) -> etree._Element:
    element = etree.SubElement(parent, f"{{{ns}}}{local}")
    for key, value in attributes.items():
        element.set(f"{{{ns}}}{key}", str(value))
    return element


def add_paragraph(body: etree._Element, ns: str, level: int, text: str, style_ids: dict[int, str]) -> None:
    """A paragraph at the end of body: a heading style when level is 1-3, the text in one run with tabs
    as tab elements and spaces kept."""
    paragraph = sub(body, ns, "p")
    if level:
        sub(sub(paragraph, ns, "pPr"), ns, "pStyle", val=style_ids[level])
    run = sub(paragraph, ns, "r")
    for position, piece in enumerate(text.split("\t")):
        if position:
            sub(run, ns, "tab")
        if piece:
            add_text(run, ns, piece)


def add_text(run: etree._Element, ns: str, piece: str) -> None:
    text = sub(run, ns, "t")
    text.text = piece
    if piece != piece.strip(" ") or "  " in piece:
        text.set(XML_SPACE, "preserve")


def add_heading_style(styles: etree._Element, ns: str, level: int, style_id: str) -> None:
    style = sub(styles, ns, "style", type="paragraph", styleId=style_id)
    sub(style, ns, "name", val=f"heading {level}")
    sub(style, ns, "basedOn", val="Normal")
    sub(style, ns, "next", val="Normal")
    sub(style, ns, "uiPriority", val=9)
    sub(style, ns, "qFormat")
    properties = sub(style, ns, "pPr")
    sub(properties, ns, "keepNext")
    sub(properties, ns, "keepLines")
    sub(properties, ns, "spacing", before=HEADING_BEFORE[level], after=0)
    sub(properties, ns, "outlineLvl", val=level - 1)
    run = sub(style, ns, "rPr")
    sub(run, ns, "b")
    sub(run, ns, "sz", val=HEADING_SIZES[level])


def new_styles() -> etree._Element:
    root = etree.Element(f"{{{W}}}styles", nsmap={"w": W})
    defaults = sub(root, W, "docDefaults")
    run = sub(sub(defaults, W, "rPrDefault"), W, "rPr")
    sub(run, W, "rFonts", ascii="Calibri", hAnsi="Calibri", eastAsia="Calibri", cs="Calibri")
    sub(run, W, "sz", val=22)
    sub(run, W, "szCs", val=22)
    sub(sub(sub(defaults, W, "pPrDefault"), W, "pPr"), W, "spacing", after=160, line=259, lineRule="auto")
    normal = sub(root, W, "style", type="paragraph", default=1, styleId="Normal")
    sub(normal, W, "name", val="Normal")
    sub(normal, W, "qFormat")
    for level in DEFAULT_IDS:
        add_heading_style(root, W, level, DEFAULT_IDS[level])
    font = sub(root, W, "style", type="character", default=1, styleId="DefaultParagraphFont")
    sub(font, W, "name", val="Default Paragraph Font")
    sub(font, W, "uiPriority", val=1)
    sub(font, W, "semiHidden")
    sub(font, W, "unhideWhenUsed")
    return root


# --- new documents ---------------------------------------------------------------------------------------


def new_document(paragraphs: Sequence[tuple[int, str]], created: str) -> bytes:
    stamp = datetime.fromisoformat(created).astimezone(UTC)
    root = etree.Element(f"{{{W}}}document", nsmap={"w": W, "r": R})
    body = sub(root, W, "body")
    for level, text in paragraphs:
        add_paragraph(body, W, level, text, DEFAULT_IDS)
    parts = [
        ("[Content_Types].xml", CONTENT_TYPES.encode()),
        ("_rels/.rels", PACKAGE_RELS.encode()),
        ("word/document.xml", to_bytes(root, True)),
        ("word/_rels/document.xml.rels", DOCUMENT_RELS.encode()),
        ("word/styles.xml", to_bytes(new_styles(), True)),
        ("docProps/core.xml", CORE.format(stamp=stamp.strftime("%Y-%m-%dT%H:%M:%SZ")).encode()),
        ("docProps/app.xml", APP.encode()),
    ]
    return zip_parts(parts, stamp.timetuple()[:6])


def zip_parts(parts: Sequence[tuple[str, bytes]], date_time: tuple[int, ...]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data in parts:
            archive.writestr(zipfile.ZipInfo(name, date_time), data, compress_type=zipfile.ZIP_DEFLATED)
    return out.getvalue()


# --- appending -------------------------------------------------------------------------------------------


def append(package: Package, paragraphs: Sequence[tuple[int, str]], max_bytes: int) -> Converted:
    root = parse(package.main, package.read(package.main))
    check_document(package.main, root)
    body = body_of(root)
    assert body is not None  # check_document
    if not paragraphs:
        return Converted(result("appended", paragraphs, count_paragraphs(body)))
    ids, changed, missing = heading_ids(package, sorted({level for level, _ in paragraphs if level}))
    add_paragraphs(body, etree.QName(root).namespace or W, paragraphs, ids)
    changed[package.main] = to_bytes(root, root.getroottree().docinfo.standalone)
    data = package.repack(changed, max_bytes=max_bytes)
    return written("appended", data, paragraphs, count_paragraphs(body), missing)


def add_paragraphs(body: etree._Element, ns: str, paragraphs: Sequence[tuple[int, str]], ids: dict[int, str]) -> None:
    """paragraphs at the end of body, before its final section properties when it has them."""
    section = body[-1] if len(body) and body[-1].tag in n.SECTION else None
    for level, text in paragraphs:
        add_paragraph(body, ns, level, text, ids)
    if section is not None:
        body.append(section)


def count_paragraphs(body: etree._Element) -> int:
    return sum(1 for child in body if child.tag in n.P)


def heading_ids(package: Package, levels: list[int]) -> tuple[dict[int, str], dict[str, bytes], bool]:
    """The style id for each heading level, the styles part if a style had to be added to it, and
    whether the document has no styles part at all (only when headings are used)."""
    name = related_part(package, package.main, "styles")
    if name is None:
        return dict(DEFAULT_IDS), {}, bool(levels)
    styles = parse(name, package.read(name))
    ids, added = choose_ids(styles, levels)
    changed = {name: to_bytes(styles, styles.getroottree().docinfo.standalone)} if added else {}
    return ids, changed, False


def choose_ids(styles: etree._Element, levels: list[int]) -> tuple[dict[int, str], bool]:
    """The style id of each heading level, adding a style to styles for each level it lacks, and
    whether any was added."""
    known = paragraph_styles(styles)
    ids, added = {}, False
    for level in levels:
        name = f"heading {level}"
        ids[level] = known.get(name) or DEFAULT_IDS[level]
        if name not in known:
            add_heading_style(styles, etree.QName(styles).namespace or W, level, ids[level])
            added = True
    return ids, added


def paragraph_styles(styles: etree._Element) -> dict[str, str]:
    """Paragraph style ids by lower-case style name."""
    found = {}
    for style in styles:
        if style.tag in n.STYLE and n.attr(style, n.W_TYPE) == "paragraph":
            label = next((child for child in style if child.tag in n.STYLE_NAME), None)
            if label is not None:
                found.setdefault((n.attr(label, n.W_VAL) or "").lower(), n.attr(style, n.W_STYLE_ID) or "")
    return found
