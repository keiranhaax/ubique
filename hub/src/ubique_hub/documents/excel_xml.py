"""XML inside Excel packages, for the converters (sandbox worker only): one safe parser setup, element
names without their namespace, and serialising a changed part.

Parts are parsed without entity expansion, DTD loading or network access, with libxml2's default size
limits (no huge_tree), and a part that declares a DTD is refused: Office files never have one. Names are
matched by local name, so both the transitional and the strict (ISO) namespaces work.
"""

from collections.abc import Iterator
from typing import IO, Any

from lxml import etree

from ubique_hub.documents.types import ConversionError

SAFE = {"resolve_entities": False, "no_network": True, "huge_tree": False, "load_dtd": False}

DAMAGED = "it is not a readable Excel workbook ({detail})"


def damaged(detail: str) -> ConversionError:
    return ConversionError(DAMAGED.format(detail=detail))


def parse(data: bytes, part: str) -> Any:
    """A whole part as an element tree."""
    try:
        root = etree.fromstring(data, etree.XMLParser(**SAFE))
    except etree.XMLSyntaxError:
        raise damaged(f"{part} is not well-formed XML") from None
    refuse_doctype(root, part)
    return root


def stream(source: IO[bytes], part: str, tags: tuple[str, ...], events: tuple[str, ...] = ("end",)) -> Iterator[tuple[str, Any]]:
    """(event, element) for the elements named in tags ("{*}row"), as the part is read."""
    checked = False
    try:
        for event, element in etree.iterparse(source, events=events, tag=tags, **SAFE):
            if not checked:
                refuse_doctype(element, part)
                checked = True
            yield event, element
    except etree.XMLSyntaxError:
        raise damaged(f"{part} is not well-formed XML") from None


def refuse_doctype(element: Any, part: str) -> None:
    if element.getroottree().docinfo.doctype:
        raise damaged(f"{part} declares a DTD, which Office files never do")


def release(element: Any) -> None:
    """Free a streamed element once it has been handled: its content and the siblings before it."""
    element.clear()
    while element.getprevious() is not None:
        del element.getparent()[0]


def local(element: Any) -> str:
    """The element's name without its namespace; "" for comments and processing instructions."""
    tag = element.tag
    return etree.QName(tag).localname if isinstance(tag, str) else ""


def children(element: Any, name: str) -> list[Any]:
    if element is None:
        return []
    return [item for item in element if local(item) == name]


def child(element: Any, name: str) -> Any:
    found = children(element, name)
    return found[0] if found else None


def namespace(element: Any) -> str:
    return etree.QName(element.tag).namespace or ""


def make(parent_or_ns: Any, tag: str, /, **attributes: str) -> Any:
    """A new element in the namespace of parent_or_ns (an element or a namespace string), not attached."""
    ns = parent_or_ns if isinstance(parent_or_ns, str) else namespace(parent_or_ns)
    return etree.Element(f"{{{ns}}}{tag}" if ns else tag, attributes)


def rel_id(element: Any) -> str:
    """The r:id attribute of an element, whatever prefix and relationships namespace it uses."""
    for key, value in element.attrib.items():
        qname = etree.QName(key)
        if qname.localname == "id" and (qname.namespace or "").endswith("/relationships"):
            return value
    return ""


def serialize(root: Any) -> bytes:
    """A whole part, with an XML declaration as Excel writes it (double quotes, the original's standalone
    flag)."""
    tree = root.getroottree()
    standalone = {True: ' standalone="yes"', False: ' standalone="no"'}.get(tree.docinfo.standalone, "")
    declaration = f'<?xml version="1.0" encoding="UTF-8"{standalone}?>\r\n'.encode()
    return declaration + etree.tostring(tree, encoding="UTF-8", xml_declaration=False)
