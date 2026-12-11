"""XML for the DOCX converters (worker side, lxml): safe parsing, the pretty-printed view and its inverse,
and line numbers in the view.

Parsing: entities are never resolved, nothing is fetched, libxml2's limits stay on (no huge-tree mode:
at most 256 levels, 10 MB per text node), and a part with a DOCTYPE is refused outright, since Word never
writes one and it is how entity bombs and external entities arrive.

The view (what read_file shows with offset >= 1 and what edit_block searches): every element whose
content is only elements and whitespace gets one line per child, indented two spaces per level, and that
whitespace is replaced by the indentation. Everything else is shown exactly as lxml serializes it: an
element with no children (a text run, `<w:t xml:space="preserve">  x </w:t>`, keeps every character),
an element with character data among its children (mixed content), and anything under
xml:space="preserve". Only XML whitespace (space, tab, CR, LF) counts as layout; a no-break space is text.

Writing back applies the same rule the other way: that layout whitespace is removed and nothing else, so
an unchanged view writes back to bytes whose view is the same text again.
"""

from lxml import etree

from ubique_hub.documents.types import ConversionError

INDENT = "  "
XML_WHITESPACE = " \t\r\n"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

PARSER = etree.XMLParser(
    resolve_entities=False,
    no_network=True,
    load_dtd=False,
    dtd_validation=False,
    huge_tree=False,
    remove_blank_text=False,
    collect_ids=False,
)

DOCTYPE = (
    "its part {name} has a DOCTYPE declaration, which Word documents never have, so it was not read (a DOCTYPE "
    "can hide an entity bomb or a reference to another file)"
)
NOT_XML = "its part {name} is not well-formed XML ({reason})"
EDIT_NOT_XML = (
    "after this edit {name} would not be well-formed XML ({reason}), so nothing was written. Check that "
    "new_string closes every tag it opens and writes & and < as &amp; and &lt;"
)


def parse(name: str, data: bytes) -> etree._Element:
    """The root element of a part, parsed safely; ConversionError for anything that is not plain XML."""
    return parse_with(name, data, NOT_XML)


def parse_view(name: str, text: str) -> etree._Element:
    """The root element of an edited view of part name."""
    return parse_with(name, text.encode("utf-8"), EDIT_NOT_XML)


def parse_with(name: str, data: bytes, message: str) -> etree._Element:
    try:
        root = etree.fromstring(data, PARSER)
    except etree.XMLSyntaxError as e:
        raise ConversionError(message.format(name=name, reason=reason(e))) from None
    info = root.getroottree().docinfo
    if info.internalDTD is not None or info.doctype:
        raise ConversionError(DOCTYPE.format(name=name))
    return root


def reason(error: etree.XMLSyntaxError) -> str:
    """libxml2's message without its source name and its advice to turn its limits off."""
    text = str(error).split(" (<string>", 1)[0]
    for advice in (", use XML_PARSE_HUGE option", ", try XML_PARSE_HUGE"):
        text = text.replace(advice, "")
    return text[:300]


def pretty(root: etree._Element) -> str:
    """The view of root's tree. Lays the tree out in place (only layout whitespace changes) and returns
    it serialized, without an XML declaration."""
    layout(root, 0, "default", indent=True)
    return etree.tostring(root, encoding="unicode")


def strip_layout(root: etree._Element) -> etree._Element:
    """Remove the layout whitespace from root's tree, in place."""
    layout(root, 0, "default", indent=False)
    return root


def layout(element: etree._Element, depth: int, space: str, *, indent: bool) -> None:
    """Indent (or strip) the whitespace between the children of element and of its descendants, where
    it is only layout (see the module docstring)."""
    if not isinstance(element.tag, str) or len(element) == 0:
        return
    space = element.get(XML_SPACE, space)
    if space == "preserve" or has_character_data(element):
        return
    inner = "\n" + INDENT * (depth + 1) if indent else None
    element.text = inner
    for child in element:
        layout(child, depth + 1, space, indent=indent)
        child.tail = inner
    element[-1].tail = "\n" + INDENT * depth if indent else None


def has_character_data(element: etree._Element) -> bool:
    """element has text that is not XML whitespace before or between its children."""
    if element.text and element.text.strip(XML_WHITESPACE):
        return True
    return any(child.tail and child.tail.strip(XML_WHITESPACE) for child in element)


def compact(name: str, text: str, standalone: bool | None = None) -> bytes:
    """The part bytes for a view: parsed, layout removed, with Word's XML declaration."""
    return to_bytes(strip_layout(parse_view(name, text)), standalone)


def to_bytes(root: etree._Element, standalone: bool | None) -> bytes:
    """root as a part: the declaration Word writes (standalone as given), then UTF-8 XML."""
    flag = {True: ' standalone="yes"', False: ' standalone="no"'}.get(standalone, "")
    head = f'<?xml version="1.0" encoding="UTF-8"{flag}?>\r\n'.encode()
    return head + etree.tostring(root, encoding="UTF-8", xml_declaration=False)


def child_lines(element: etree._Element, line: int, count: int | None = None) -> list[int]:
    """The line of the view where each of element's first count children (all by default) starts,
    given that element's start tag is on line. Exact: start tags hold no newline (lxml writes one in an
    attribute as &#10;), so lines advance only with the newlines in text, tails, comments and children."""
    children = list(element) if count is None else list(element)[:count]
    line += (element.text or "").count("\n")
    starts = []
    for position, child in enumerate(children):
        starts.append(line)
        if position + 1 < len(children):
            line += newlines(child) + (child.tail or "").count("\n")
    return starts


def newlines(node: etree._Element) -> int:
    """Newlines in node's serialization, its tail excluded."""
    return etree.tostring(node, encoding="unicode", with_tail=False).count("\n")
