"""Checks before cells change, inside the sandbox worker: parts of the workbook that hold cells of their own
and would be broken by a plain write. Each refusal names what is in the way.

- A table's header row: Excel keeps each column's name in the table part as well, and a header cell that
  no longer matches makes Excel repair the file. Writing the same name again is fine.
- A pivot table's cells: Excel rebuilds them from the pivot cache; the source cells are what to change.

Merged ranges and array formulas are checked while the sheet is rewritten (excel_edit), where they are
found.
"""

from typing import Any

from ubique_hub.documents import excel_xml as xml
from ubique_hub.documents.excel_edit import Changes, area_or_damage
from ubique_hub.documents.excel_package import Package, Sheet
from ubique_hub.documents.excel_refs import Area, cell_name
from ubique_hub.documents.types import ConversionError


def check_guards(package: Package, sheet: Sheet, changes: Changes) -> None:
    if changes.area is None:
        return
    for rel in package.rels(sheet.part):
        if rel.type == "table" and package.has(rel.target):
            check_table(package.tree(rel.target), changes, rel.target)
        elif rel.type == "pivotTable" and package.has(rel.target):
            check_pivot(package.tree(rel.target), changes, rel.target)


def changed_cells(changes: Changes, area: Area) -> list[tuple[int, int, Any]]:
    """The changes inside area, in reading order."""
    return [
        (row, col, value)
        for row in range(area.top, area.bottom + 1)
        for col, value in sorted(changes.cells.get(row, {}).items())
        if area.contains(row, col)
    ]


def check_table(root: Any, changes: Changes, part: str) -> None:
    """Header cells may only be written with the names the table already gives their columns."""
    area = area_or_damage(root.get("ref"), part, "a table range")
    assert changes.area is not None
    overlap = Area(area.top, area.left, area.top, area.right).intersection(changes.area)
    if root.get("headerRowCount") == "0" or overlap is None:
        return
    names = column_names(root)
    for row, col, value in changed_cells(changes, overlap):
        expected = names[col - area.left] if col - area.left < len(names) else ""
        if value != expected:
            raise header_refusal(root, area, cell_name(row, col), expected)


def column_names(root: Any) -> list[str]:
    return [item.get("name") or "" for item in xml.children(xml.child(root, "tableColumns"), "tableColumn")]


def header_refusal(root: Any, area: Area, cell: str, expected: str) -> ConversionError:
    table = root.get("displayName") or root.get("name") or "?"
    return ConversionError(
        f'{cell} is in the header row of the table "{table}" ({area.name}), and Excel keeps a table\'s column names '
        f'in the table itself, so edit_block does not change them (the column is "{expected}"). Rename the column '
        "in Excel, or change the cells below the header."
    )


def check_pivot(root: Any, changes: Changes, part: str) -> None:
    location = xml.child(root, "location")
    if location is None:
        return
    area = area_or_damage(location.get("ref"), part, "a pivot table range")
    assert changes.area is not None
    overlap = area.intersection(changes.area)
    touched = changed_cells(changes, overlap) if overlap else []
    if touched:
        row, col, _ = touched[0]
        raise ConversionError(
            f'{cell_name(row, col)} is part of the pivot table "{root.get("name") or "?"}" ({area.name}), which Excel '
            "rebuilds from its source data; change the source cells instead"
        )
