"""Workbook-level changes that go with a cell edit, inside the sandbox worker. Each touches one small part,
parsed whole and serialised again; every other part is copied unchanged by excel_package.save.

- the calculation chain (xl/calcChain.xml) is dropped: it lists formula cells, and a stale one makes
  Excel repair the file; Excel rebuilds it;
- the workbook's calcPr gets fullCalcOnLoad="1", so Excel and LibreOffice recalculate on open;
- the styles get a cell format with a date or time number format when a date goes into a cell without
  one (a copy of the cell's format, so its font, fill and borders stay);
- a new worksheet (write_file append to a sheet that does not exist): its part, relationship, content
  type and entry in the workbook;
- the macro-enabled content type for a new .xlsm.
"""

import copy
import posixpath
from typing import Any

from ubique_hub.documents import excel_xml as xml
from ubique_hub.documents.excel_cells import style_index, style_kinds
from ubique_hub.documents.excel_package import Package, rels_part, save
from ubique_hub.documents.types import ConversionError

CONTENT_TYPES = "[Content_Types].xml"
WORKSHEET_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
MACRO_MAIN_TYPE = "application/vnd.ms-excel.sheet.macroEnabled.main+xml"
TRANSITIONAL_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
DATE_FORMATS = {"date": "14", "datetime": "22", "time": "21", "duration": "46"}
"""Excel's built-in number formats: short date, date and time, h:mm:ss, [h]:mm:ss."""
BEFORE_CALC = {
    "fileVersion",
    "fileSharing",
    "workbookPr",
    "workbookProtection",
    "bookViews",
    "sheets",
    "functionGroups",
    "externalReferences",
    "definedNames",
}
"""The workbook's children that come before calcPr in the schema."""
NO_STYLES = (
    "it has no styles part, so a date cannot be given a date format here. Write the date as text with a "
    "leading apostrophe ('2024-03-15), or save the workbook in Excel first"
)


class BookEdit:
    """The parts a change touches, loaded once and written back by save()."""

    def __init__(self, package: Package):
        self.package = package
        self.trees: dict[str, Any] = {}
        self.dirty: set[str] = set()
        self.replaced: dict[str, bytes] = {}
        self.removed: set[str] = set()
        self.added: list[tuple[str, bytes]] = []
        self.styles = StyleBook(self)

    def tree(self, part: str, change: bool = True) -> Any:
        """The part as a tree; change=False only reads it, so it is not written back."""
        if part not in self.trees:
            self.trees[part] = self.package.tree(part)
        if change:
            self.dirty.add(part)
        return self.trees[part]

    def replace(self, part: str, data: bytes) -> None:
        self.replaced[part] = data

    def save(self) -> bytes:
        trees = {part: xml.serialize(self.trees[part]) for part in self.dirty}
        return save(self.package, {**trees, **self.replaced}, self.removed, self.added)

    # --- calculation ---------------------------------------------------------------------------------

    def drop_calc_chain(self) -> bool:
        rel = self.package.rel(self.package.workbook, "calcChain")
        if rel is None:
            return False
        self.removed.add(rel.target)
        rels = self.tree(rels_part(self.package.workbook))
        for item in xml.children(rels, "Relationship"):
            if item.get("Id") == rel.id:
                rels.remove(item)
        self.drop_override(rel.target)
        return True

    def drop_override(self, part: str) -> None:
        types = self.tree(CONTENT_TYPES)
        for item in xml.children(types, "Override"):
            if item.get("PartName") == "/" + part:
                types.remove(item)

    def full_calc_on_load(self) -> None:
        root = self.tree(self.package.workbook)
        calc = xml.child(root, "calcPr")
        if calc is None:
            calc = xml.make(root, "calcPr")
            root.insert(calc_position(root), calc)
        calc.set("fullCalcOnLoad", "1")

    # --- sheets and content types --------------------------------------------------------------------

    def add_sheet(self, name: str) -> str:
        """A new empty worksheet named name at the end of the workbook; returns its part name. Its bytes
        are added by the caller (add_part)."""
        part = self.free_part()
        rel_id = self.new_relationship(part)
        root = self.tree(self.package.workbook)
        sheets = xml.child(root, "sheets")
        ids = [int(item.get("sheetId") or 0) for item in xml.children(sheets, "sheet") if (item.get("sheetId") or "").isdigit()]
        entry = xml.make(root, "sheet", name=name, sheetId=str(max(ids, default=0) + 1))
        entry.set(f"{{{self.rel_namespace(sheets)}}}id", rel_id)
        sheets.append(entry)
        types = self.tree(CONTENT_TYPES)
        types.append(xml.make(types, "Override", PartName="/" + part, ContentType=WORKSHEET_TYPE))
        return part

    def add_part(self, part: str, data: bytes) -> None:
        self.added.append((part, data))

    def free_part(self) -> str:
        folder = posixpath.join(posixpath.dirname(self.package.workbook), "worksheets")
        taken = set(self.package.infos) | {part for part, _ in self.added}
        number = 1
        while posixpath.join(folder, f"sheet{number}.xml") in taken:
            number += 1
        return posixpath.join(folder, f"sheet{number}.xml")

    def new_relationship(self, part: str) -> str:
        rels = self.tree(rels_part(self.package.workbook))
        items = xml.children(rels, "Relationship")
        taken = {item.get("Id") for item in items}
        number = len(items) + 1
        while f"rId{number}" in taken:
            number += 1
        sheet_type = next((item.get("Type") for item in items if (item.get("Type") or "").endswith("/worksheet")), None)
        target = posixpath.relpath(part, posixpath.dirname(self.package.workbook))
        rels.append(
            xml.make(rels, "Relationship", Id=f"rId{number}", Type=sheet_type or TRANSITIONAL_REL + "/worksheet", Target=target)
        )
        return f"rId{number}"

    def rel_namespace(self, sheets: Any) -> str:
        for item in xml.children(sheets, "sheet"):
            for key in item.attrib:
                if key.startswith("{") and key.endswith("}id"):
                    return key[1:-3]
        return TRANSITIONAL_REL

    def macro_enabled(self) -> None:
        types = self.tree(CONTENT_TYPES)
        for item in xml.children(types, "Override"):
            if item.get("PartName") == "/" + self.package.workbook:
                item.set("ContentType", MACRO_MAIN_TYPE)


def calc_position(root: Any) -> int:
    position = 0
    for index, item in enumerate(root):
        if xml.local(item) in BEFORE_CALC:
            position = index + 1
    return position


class StyleBook:
    """The workbook's cell formats, read and, for dates, extended."""

    def __init__(self, book: BookEdit):
        self.book = book
        self.part = ""
        self.kinds: list[str | None] | None = None

    def load(self) -> Any:
        rel = self.book.package.rel(self.book.package.workbook, "styles")
        if rel is None or not self.book.package.has(rel.target):
            raise ConversionError(NO_STYLES)
        self.part = rel.target
        root = self.book.tree(rel.target, change=False)
        if self.kinds is None:
            self.kinds = list(style_kinds(root))
        return root

    def date_style(self, current: str | None, kind: str) -> str:
        """The s attribute for a date of kind in a cell whose s is current: current when its format already
        shows a date or time, else a copy of it with Excel's built-in format for kind."""
        root = self.load()
        assert self.kinds is not None
        base = style_index(current)
        if base < len(self.kinds) and self.kinds[base]:
            return str(base)
        return str(self.date_copy(root, base, kind))

    def date_copy(self, root: Any, base: int, kind: str) -> int:
        formats = xml.child(root, "cellXfs")
        if formats is None:
            raise xml.damaged(f"{self.part} has no cell formats (cellXfs)")
        items = xml.children(formats, "xf")
        source = items[base] if base < len(items) else (items[0] if items else None)
        new = copy.deepcopy(source) if source is not None else xml.make(formats, "xf", fontId="0", fillId="0", borderId="0", xfId="0")
        new.tail = None
        new.set("numFmtId", DATE_FORMATS[kind])
        new.set("applyNumberFormat", "1")
        for index, item in enumerate(items):
            if same(item, new):
                return index
        formats.append(new)
        formats.set("count", str(len(items) + 1))
        self.book.dirty.add(self.part)
        assert self.kinds is not None
        self.kinds.append(kind)
        return len(items)


def same(first: Any, second: Any) -> bool:
    """Two cell formats with the same attributes and the same children (alignment, protection)."""
    return signature(first) == signature(second)


def signature(element: Any) -> tuple[Any, ...]:
    return (xml.local(element), sorted(element.attrib.items()), [signature(item) for item in element])
