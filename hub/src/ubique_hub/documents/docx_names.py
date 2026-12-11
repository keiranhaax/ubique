"""Element and attribute names the DOCX converters look for, in transitional and in Strict Open XML.

Each name is a frozenset of Clark names ("{namespace}local"), so `element.tag in P` matches a paragraph in
either flavour; attribute names are tuples to try in order with attr(). No document library is imported.
"""

W_NS = ("http://schemas.openxmlformats.org/wordprocessingml/2006/main", "http://purl.oclc.org/ooxml/wordprocessingml/main")
R_NS = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "http://purl.oclc.org/ooxml/officeDocument/relationships",
)
A_NS = ("http://schemas.openxmlformats.org/drawingml/2006/main", "http://purl.oclc.org/ooxml/drawingml/main")
WP_NS = (
    "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing",
    "http://purl.oclc.org/ooxml/drawingml/wordprocessingDrawing",
)
MC_NS = ("http://schemas.openxmlformats.org/markup-compatibility/2006",)
V_NS = ("urn:schemas-microsoft-com:vml",)
O_TITLE = ("{urn:schemas-microsoft-com:office:office}title",)


def names(namespaces: tuple[str, ...], local: str) -> frozenset[str]:
    return frozenset(f"{{{ns}}}{local}" for ns in namespaces)


def attributes(namespaces: tuple[str, ...], local: str) -> tuple[str, ...]:
    return tuple(f"{{{ns}}}{local}" for ns in namespaces)


def w(local: str) -> frozenset[str]:
    return names(W_NS, local)


def attr(element, keys: tuple[str, ...]) -> str | None:
    """The first of keys that element has, or None."""
    for key in keys:
        value = element.get(key)
        if value is not None:
            return value
    return None


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


DOCUMENT = w("document")
BODY = w("body")
P = w("p")
TBL = w("tbl")
TR = w("tr")
TC = w("tc")
T = w("t")
TAB = w("tab") | w("ptab")
BREAK = w("br") | w("cr")
NO_BREAK_HYPHEN = w("noBreakHyphen")
OBJECTS = w("drawing") | w("pict") | w("object")
TEXT_BOX = w("txbxContent")
SECTION = w("sectPr")
PARAGRAPH_PROPERTIES = w("pPr")
PARAGRAPH_STYLE = w("pStyle")
TABLE_GRID = w("tblGrid")
GRID_COLUMN = w("gridCol")
HEADER_REFERENCES = w("headerReference") | w("footerReference")
ALTERNATE = names(MC_NS, "AlternateContent")
FRAMES = names(WP_NS, "inline") | names(WP_NS, "anchor")
DRAWING_PROPERTIES = names(WP_NS, "docPr")
BLIP = names(A_NS, "blip")
IMAGE_DATA = names(V_NS, "imagedata")

STYLE = w("style")
STYLE_NAME = w("name")

W_VAL = attributes(W_NS, "val")
W_STYLE_ID = attributes(W_NS, "styleId")
W_TYPE = attributes(W_NS, "type")
R_ID = attributes(R_NS, "id")
R_EMBED = attributes(R_NS, "embed")
R_LINK = attributes(R_NS, "link")
