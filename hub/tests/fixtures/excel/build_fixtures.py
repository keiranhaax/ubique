"""Builds the Excel fixtures in this directory. Run from hub/: uv run python tests/fixtures/excel/build_fixtures.py

handmade.xlsx, macro.xlsm and pivot.xlsx are assembled part by part with zipfile from the XML below, modelled
on what Excel 2016 writes; no spreadsheet library touches them. chart_image.xlsx is made with openpyxl (a bar
chart, a PNG from ../images and a chart sheet), because a drawing and chart parts by hand would be long and
the edit tests only need them to survive byte for byte.
"""

import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
DECL = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
WORKSHEET = "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
REL_WS = R + "/worksheet"


def types(main: str, overrides: dict[str, str], defaults: dict[str, str] | None = None) -> str:
    base = {"rels": "application/vnd.openxmlformats-package.relationships+xml", "xml": "application/xml"}
    defaults_xml = "".join(f'<Default Extension="{e}" ContentType="{c}"/>' for e, c in {**base, **(defaults or {})}.items())
    parts = {"/xl/workbook.xml": main, **overrides}
    parts["/docProps/core.xml"] = "application/vnd.openxmlformats-package.core-properties+xml"
    parts["/docProps/app.xml"] = "application/vnd.openxmlformats-officedocument.extended-properties+xml"
    overrides_xml = "".join(f'<Override PartName="{p}" ContentType="{c}"/>' for p, c in parts.items())
    return f'{DECL}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">{defaults_xml}{overrides_xml}</Types>'


def rels(entries: list[tuple[str, str, str]]) -> str:
    body = "".join(f'<Relationship Id="{i}" Type="{t}" Target="{target}"/>' for i, t, target in entries)
    return f'{DECL}<Relationships xmlns="{PKG}">{body}</Relationships>'


ROOT_RELS = rels(
    [
        ("rId3", R + "/extended-properties", "docProps/app.xml"),
        ("rId2", PKG + "/metadata/core-properties", "docProps/core.xml"),
        ("rId1", R + "/officeDocument", "xl/workbook.xml"),
    ]
)

CORE = (
    f'{DECL}<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
    'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"><dc:creator>Ubique fixtures</dc:creator>'
    '<dcterms:created xsi:type="dcterms:W3CDTF">2026-12-04T00:00:00Z</dcterms:created></cp:coreProperties>'
)


def app(names: list[str]) -> str:
    titles = "".join(f"<vt:lpstr>{n}</vt:lpstr>" for n in names)
    return (
        f'{DECL}<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" '
        'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"><Application>Microsoft Excel'
        f'</Application><TitlesOfParts><vt:vector size="{len(names)}" baseType="lpstr">{titles}</vt:vector>'
        "</TitlesOfParts></Properties>"
    )


STYLES = (
    f'{DECL}<styleSheet xmlns="{MAIN}"><numFmts count="1"><numFmt numFmtId="164" formatCode="yyyy\\-mm\\-dd\\ hh:mm"/>'
    '</numFmts><fonts count="2"><font><sz val="11"/><color theme="1"/><name val="Calibri"/><family val="2"/>'
    '<scheme val="minor"/></font><font><b/><sz val="11"/><color theme="1"/><name val="Calibri"/><family val="2"/>'
    '<scheme val="minor"/></font></fonts><fills count="2"><fill><patternFill patternType="none"/></fill><fill>'
    '<patternFill patternType="gray125"/></fill></fills><borders count="1"><border><left/><right/><top/><bottom/>'
    '<diagonal/></border></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>'
    '</cellStyleXfs><cellXfs count="6"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
    '<xf numFmtId="14" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
    '<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
    '<xf numFmtId="21" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
    '<xf numFmtId="46" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
    '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles><dxfs count="0"/>'
    '<tableStyles count="0" defaultTableStyle="TableStyleMedium2" defaultPivotStyle="PivotStyleLight16"/></styleSheet>'
)

SHEET_OPEN = (
    f'{DECL}<worksheet xmlns="{MAIN}" xmlns:r="{R}" '
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" mc:Ignorable="x14ac xr xr2 xr3" '
    'xmlns:x14ac="http://schemas.microsoft.com/office/spreadsheetml/2009/9/ac" '
    'xmlns:xr="http://schemas.microsoft.com/office/spreadsheetml/2014/revision" '
    'xmlns:xr2="http://schemas.microsoft.com/office/spreadsheetml/2015/revision2" '
    'xmlns:xr3="http://schemas.microsoft.com/office/spreadsheetml/2016/revision3" '
    'xr:uid="{00000000-0001-0000-0000-000000000000}">'
)

MARGINS = '<pageMargins left="0.7" right="0.7" top="0.75" bottom="0.75" header="0.3" footer="0.3"/>'

# handmade.xlsx ------------------------------------------------------------------------------------

STRINGS = [
    "<t>Quarterly sales</t>",
    "<t>Region</t>",
    "<t>Q1</t>",
    "<t>Q2</t>",
    "<t>Total</t>",
    "<t>North</t>",
    "<t>South</t>",
    "<t>East</t>",
    "<t>Sum</t>",
    '<r><rPr><b/><sz val="11"/></rPr><t>Bold</t></r><r><t xml:space="preserve"> and plain</t></r>',
    "<t>2024-01-01</t>",
    "<t>hidden note</t>",
    '<t>東京</t><rPh sb="0" eb="2"><t>トウキョウ</t></rPh><phoneticPr fontId="1"/>',
    "<t>=not a formula</t>",
]

SHARED_STRINGS = (
    f'{DECL}<sst xmlns="{MAIN}" count="{len(STRINGS) + 4}" uniqueCount="{len(STRINGS)}">'
    + "".join(f"<si>{s}</si>" for s in STRINGS)
    + "</sst>"
)

SALES = (
    SHEET_OPEN
    + '<dimension ref="A1:F10"/><sheetViews><sheetView tabSelected="1" workbookViewId="0"/></sheetViews>'
    '<sheetFormatPr defaultRowHeight="15" x14ac:dyDescent="0.25"/><cols><col min="1" max="1" width="12" '
    'customWidth="1"/></cols><sheetData>'
    '<row r="1" spans="1:6" x14ac:dyDescent="0.25"><c r="A1" s="5" t="s"><v>0</v></c></row>'
    '<row r="2" spans="1:6" x14ac:dyDescent="0.25"><c r="A2" s="5" t="s"><v>1</v></c><c r="B2" s="5" t="s"><v>2</v>'
    '</c><c r="C2" s="5" t="s"><v>3</v></c><c r="D2" s="5" t="s"><v>4</v></c></row>'
    '<row r="3" spans="1:6" x14ac:dyDescent="0.25"><c r="A3" t="s"><v>5</v></c><c r="B3"><v>100</v></c><c r="C3">'
    '<v>150.5</v></c><c r="D3"><f t="shared" ref="D3:D5" si="0">B3+C3</f><v>250.5</v></c><c r="E3" t="e"><f>B3/0</f>'
    '<v>#DIV/0!</v></c><c r="F3" t="b"><v>1</v></c></row>'
    '<row r="4" spans="1:6" x14ac:dyDescent="0.25"><c r="A4" t="s"><v>6</v></c><c r="B4"><v>200</v></c><c r="C4">'
    '<v>-50</v></c><c r="D4"><f t="shared" si="0"/><v>150</v></c><c r="F4" t="inlineStr"><is><t>inline text</t></is>'
    "</c></row>"
    '<row r="5" spans="1:6" x14ac:dyDescent="0.25"><c r="A5" t="s"><v>7</v></c><c r="B5"><v>0.1</v></c><c r="C5">'
    '<v>1E+20</v></c><c r="D5"><f t="shared" si="0"/><v>1.0000000000000001E+20</v></c><c r="F5" t="s"><v>9</v></c>'
    "</row>"
    '<row r="6" spans="1:6" x14ac:dyDescent="0.25"><c r="A6" t="s"><v>8</v></c><c r="B6"><f>SUM(B3:B5)</f>'
    '<v>300.1</v></c><c r="C6" t="str"><f>A3&amp;"-"&amp;A4</f><v>North-South</v></c></row>'
    '<row r="8" s="5" customFormat="1" x14ac:dyDescent="0.25"/><row r="10"><c r="B10" s="5"/></row>'
    '</sheetData><mergeCells count="1"><mergeCell ref="A1:C1"/></mergeCells>'
    + MARGINS
    + '<tableParts count="1"><tablePart r:id="rId1"/></tableParts></worksheet>'
)

DATES = (
    SHEET_OPEN
    + '<dimension ref="A1:B8"/><sheetViews><sheetView workbookViewId="0"/></sheetViews>'
    '<sheetFormatPr defaultRowHeight="15" x14ac:dyDescent="0.25"/><sheetData>'
    '<row r="1"><c r="A1" s="1"><v>45366</v></c><c r="B1" t="s"><v>12</v></c></row>'
    '<row r="2"><c r="A2" s="2"><v>45366.5</v></c></row>'
    '<row r="3"><c r="A3" s="3"><v>0.75</v></c></row>'
    '<row r="4"><c r="A4" s="4"><v>1.5</v></c></row>'
    '<row r="5"><c r="A5" t="s"><v>10</v></c></row>'
    '<row r="6"><c r="A6"><v>1.5</v></c></row>'
    '<row r="7"><c r="A7" t="s"><v>13</v></c></row>'
    '<row r="8"><c r="A8" s="1"><v>45366.25</v></c></row>'
    "</sheetData>" + MARGINS + "</worksheet>"
)

NOTES = (
    SHEET_OPEN
    + "<sheetData>"
    '<row><c t="s"><v>11</v></c><c><v>2</v></c></row><row><c><v>3</v></c></row>'
    "</sheetData>" + MARGINS + "</worksheet>"
)

TABLE = (
    f'{DECL}<table xmlns="{MAIN}" id="1" name="SalesTable" displayName="SalesTable" ref="A2:D5" '
    'totalsRowShown="0"><autoFilter ref="A2:D5"/><tableColumns count="4"><tableColumn id="1" name="Region"/>'
    '<tableColumn id="2" name="Q1"/><tableColumn id="3" name="Q2"/><tableColumn id="4" name="Total"/>'
    '</tableColumns><tableStyleInfo name="TableStyleMedium2" showFirstColumn="0" showLastColumn="0" '
    'showRowStripes="1" showColumnStripes="0"/></table>'
)

CALC_CHAIN = (
    f'{DECL}<calcChain xmlns="{MAIN}"><c r="D3" i="1"/><c r="E3"/><c r="D4"/><c r="D5"/><c r="B6"/><c r="C6"/>'
    "</calcChain>"
)

WORKBOOK_OPEN = (
    f'{DECL}<workbook xmlns="{MAIN}" xmlns:r="{R}" '
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" mc:Ignorable="x15 xr xr6 xr10 xr2" '
    'xmlns:x15="http://schemas.microsoft.com/office/spreadsheetml/2010/11/main" '
    'xmlns:xr="http://schemas.microsoft.com/office/spreadsheetml/2014/revision" '
    'xmlns:xr6="http://schemas.microsoft.com/office/spreadsheetml/2016/revision6" '
    'xmlns:xr10="http://schemas.microsoft.com/office/spreadsheetml/2016/revision10" '
    'xmlns:xr2="http://schemas.microsoft.com/office/spreadsheetml/2015/revision2">'
    '<fileVersion appName="xl" lastEdited="7" lowestEdited="7" rupBuild="27328"/>'
)

HANDMADE_WORKBOOK = (
    WORKBOOK_OPEN
    + '<workbookPr defaultThemeVersion="166925"/><bookViews><workbookView xWindow="0" yWindow="0" '
    'windowWidth="28800" windowHeight="12300"/></bookViews><sheets><sheet name="Sales" sheetId="1" r:id="rId1"/>'
    '<sheet name="Dates" sheetId="2" r:id="rId2"/><sheet name="Notes" sheetId="3" state="hidden" r:id="rId3"/>'
    '</sheets><definedNames><definedName name="Rate">Sales!$B$3</definedName></definedNames>'
    '<calcPr calcId="191029"/></workbook>'
)

SHEET_TYPES = {f"/xl/worksheets/sheet{n}.xml": WORKSHEET for n in (1, 2, 3)}


def handmade() -> dict[str, str]:
    return {
        "[Content_Types].xml": types(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
            {
                **SHEET_TYPES,
                "/xl/styles.xml": "application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml",
                "/xl/sharedStrings.xml": "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml",
                "/xl/calcChain.xml": "application/vnd.openxmlformats-officedocument.spreadsheetml.calcChain+xml",
                "/xl/tables/table1.xml": "application/vnd.openxmlformats-officedocument.spreadsheetml.table+xml",
            },
        ),
        "_rels/.rels": ROOT_RELS,
        "docProps/app.xml": app(["Sales", "Dates", "Notes"]),
        "docProps/core.xml": CORE,
        "xl/workbook.xml": HANDMADE_WORKBOOK,
        "xl/_rels/workbook.xml.rels": rels(
            [
                ("rId1", REL_WS, "worksheets/sheet1.xml"),
                ("rId2", REL_WS, "worksheets/sheet2.xml"),
                ("rId3", REL_WS, "worksheets/sheet3.xml"),
                ("rId4", R + "/styles", "styles.xml"),
                ("rId5", R + "/sharedStrings", "sharedStrings.xml"),
                ("rId6", R + "/calcChain", "calcChain.xml"),
            ]
        ),
        "xl/worksheets/sheet1.xml": SALES,
        "xl/worksheets/sheet2.xml": DATES,
        "xl/worksheets/sheet3.xml": NOTES,
        "xl/worksheets/_rels/sheet1.xml.rels": rels([("rId1", R + "/table", "../tables/table1.xml")]),
        "xl/tables/table1.xml": TABLE,
        "xl/styles.xml": STYLES,
        "xl/sharedStrings.xml": SHARED_STRINGS,
        "xl/calcChain.xml": CALC_CHAIN,
    }


# macro.xlsm -----------------------------------------------------------------------------------------

VBA_PLACEHOLDER = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"Ubique fixture: a stand-in for a VBA project, not real VBA." * 8


def macro() -> dict[str, str | bytes]:
    sheet = (
        f'{DECL}<worksheet xmlns="{MAIN}" xmlns:r="{R}"><sheetPr codeName="Sheet1"/><dimension ref="A1:B1"/>'
        '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>macro book</t></is></c><c r="B1"><v>1</v></c></row>'
        "</sheetData>" + MARGINS + "</worksheet>"
    )
    workbook = (
        WORKBOOK_OPEN + '<workbookPr codeName="ThisWorkbook"/><sheets><sheet name="Macro" sheetId="1" r:id="rId1"/>'
        '</sheets><calcPr calcId="191029"/></workbook>'
    )
    return {
        "[Content_Types].xml": types(
            "application/vnd.ms-excel.sheet.macroEnabled.main+xml",
            {
                "/xl/worksheets/sheet1.xml": WORKSHEET,
                "/xl/styles.xml": "application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml",
            },
            {"bin": "application/vnd.ms-office.vbaProject"},
        ),
        "_rels/.rels": ROOT_RELS,
        "docProps/app.xml": app(["Macro"]),
        "docProps/core.xml": CORE,
        "xl/workbook.xml": workbook,
        "xl/_rels/workbook.xml.rels": rels(
            [
                ("rId1", REL_WS, "worksheets/sheet1.xml"),
                ("rId2", R + "/styles", "styles.xml"),
                ("rId3", "http://schemas.microsoft.com/office/2006/relationships/vbaProject", "vbaProject.bin"),
            ]
        ),
        "xl/worksheets/sheet1.xml": sheet,
        "xl/styles.xml": STYLES,
        "xl/vbaProject.bin": VBA_PLACEHOLDER,
    }


# pivot.xlsx ------------------------------------------------------------------------------------------


def pivot() -> dict[str, str]:
    data = (
        f'{DECL}<worksheet xmlns="{MAIN}" xmlns:r="{R}"><dimension ref="A1:B4"/><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>Fruit</t></is></c><c r="B1" t="inlineStr"><is><t>Qty</t></is></c>'
        '</row><row r="2"><c r="A2" t="inlineStr"><is><t>Apple</t></is></c><c r="B2"><v>3</v></c></row>'
        '<row r="3"><c r="A3" t="inlineStr"><is><t>Pear</t></is></c><c r="B3"><v>5</v></c></row>'
        '<row r="4"><c r="A4" t="inlineStr"><is><t>Apple</t></is></c><c r="B4"><v>2</v></c></row>'
        "</sheetData>" + MARGINS + "</worksheet>"
    )
    report = (
        f'{DECL}<worksheet xmlns="{MAIN}" xmlns:r="{R}"><dimension ref="A3:B5"/><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>Report</t></is></c></row>'
        '<row r="3"><c r="A3" t="inlineStr"><is><t>Fruit</t></is></c><c r="B3" t="inlineStr"><is><t>Sum of Qty</t>'
        '</is></c></row><row r="4"><c r="A4" t="inlineStr"><is><t>Apple</t></is></c><c r="B4"><v>5</v></c></row>'
        '<row r="5"><c r="A5" t="inlineStr"><is><t>Pear</t></is></c><c r="B5"><v>5</v></c></row>'
        "</sheetData>" + MARGINS + "</worksheet>"
    )
    table = (
        f'{DECL}<pivotTableDefinition xmlns="{MAIN}" name="FruitPivot" cacheId="1" dataCaption="Values" '
        'applyNumberFormats="0" applyBorderFormats="0" applyFontFormats="0" applyPatternFormats="0" '
        'applyAlignmentFormats="0" applyWidthHeightFormats="1" updatedVersion="8" minRefreshableVersion="3" '
        'createdVersion="8" indent="0" outline="1" outlineData="1"><location ref="A3:B5" firstHeaderRow="1" '
        'firstDataRow="1" firstDataCol="1"/><pivotFields count="2"><pivotField axis="axisRow" showAll="0"><items '
        'count="3"><item x="0"/><item x="1"/><item t="default"/></items></pivotField><pivotField dataField="1" '
        'showAll="0"/></pivotFields><rowFields count="1"><field x="0"/></rowFields><dataFields count="1">'
        '<dataField name="Sum of Qty" fld="1" baseField="0" baseItem="0"/></dataFields></pivotTableDefinition>'
    )
    cache = (
        f'{DECL}<pivotCacheDefinition xmlns="{MAIN}" xmlns:r="{R}" r:id="rId1" refreshOnLoad="1" '
        'createdVersion="8" refreshedVersion="8" minRefreshableVersion="3" recordCount="3"><cacheSource '
        'type="worksheet"><worksheetSource ref="A1:B4" sheet="Data"/></cacheSource><cacheFields count="2">'
        '<cacheField name="Fruit" numFmtId="0"><sharedItems count="2"><s v="Apple"/><s v="Pear"/></sharedItems>'
        '</cacheField><cacheField name="Qty" numFmtId="0"><sharedItems containsSemiMixedTypes="0" '
        'containsString="0" containsNumber="1" containsInteger="1" minValue="2" maxValue="5"/></cacheField>'
        "</cacheFields></pivotCacheDefinition>"
    )
    records = (
        f'{DECL}<pivotCacheRecords xmlns="{MAIN}" count="3"><r><x v="0"/><n v="3"/></r><r><x v="1"/><n v="5"/></r>'
        '<r><x v="0"/><n v="2"/></r></pivotCacheRecords>'
    )
    workbook = (
        WORKBOOK_OPEN + '<workbookPr/><sheets><sheet name="Data" sheetId="1" r:id="rId1"/><sheet name="Report" '
        'sheetId="2" r:id="rId2"/></sheets><calcPr calcId="191029"/><pivotCaches><pivotCache cacheId="1" '
        'r:id="rId4"/></pivotCaches></workbook>'
    )
    cache_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.pivotCache"
    return {
        "[Content_Types].xml": types(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
            {
                "/xl/worksheets/sheet1.xml": WORKSHEET,
                "/xl/worksheets/sheet2.xml": WORKSHEET,
                "/xl/styles.xml": "application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml",
                "/xl/pivotTables/pivotTable1.xml": "application/vnd.openxmlformats-officedocument.spreadsheetml.pivotTable+xml",
                "/xl/pivotCache/pivotCacheDefinition1.xml": cache_type + "Definition+xml",
                "/xl/pivotCache/pivotCacheRecords1.xml": cache_type + "Records+xml",
            },
        ),
        "_rels/.rels": ROOT_RELS,
        "docProps/app.xml": app(["Data", "Report"]),
        "docProps/core.xml": CORE,
        "xl/workbook.xml": workbook,
        "xl/_rels/workbook.xml.rels": rels(
            [
                ("rId1", REL_WS, "worksheets/sheet1.xml"),
                ("rId2", REL_WS, "worksheets/sheet2.xml"),
                ("rId3", R + "/styles", "styles.xml"),
                ("rId4", R + "/pivotCacheDefinition", "pivotCache/pivotCacheDefinition1.xml"),
            ]
        ),
        "xl/worksheets/sheet1.xml": data,
        "xl/worksheets/sheet2.xml": report,
        "xl/worksheets/_rels/sheet2.xml.rels": rels([("rId1", R + "/pivotTable", "../pivotTables/pivotTable1.xml")]),
        "xl/pivotTables/pivotTable1.xml": table,
        "xl/pivotTables/_rels/pivotTable1.xml.rels": rels(
            [("rId1", R + "/pivotCacheDefinition", "../pivotCache/pivotCacheDefinition1.xml")]
        ),
        "xl/pivotCache/pivotCacheDefinition1.xml": cache,
        "xl/pivotCache/_rels/pivotCacheDefinition1.xml.rels": rels(
            [("rId1", R + "/pivotCacheRecords", "pivotCacheRecords1.xml")]
        ),
        "xl/pivotCache/pivotCacheRecords1.xml": records,
        "xl/styles.xml": STYLES,
    }


def assemble(name: str, parts: dict[str, str | bytes]) -> None:
    with zipfile.ZipFile(HERE / name, "w", zipfile.ZIP_DEFLATED) as book:
        for part, content in parts.items():
            info = zipfile.ZipInfo(part, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            book.writestr(info, content.encode("utf-8") if isinstance(content, str) else content)


def chart_image() -> None:
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.drawing.image import Image

    book = Workbook()
    data = book.active
    data.title = "Data"
    for row in [["Month", "Sales"], ["Jan", 10], ["Feb", 20], ["Mar", 15]]:
        data.append(row)
    chart = BarChart()
    chart.add_data(Reference(data, min_col=2, min_row=1, max_row=4), titles_from_data=True)
    chart.set_categories(Reference(data, min_col=1, min_row=2, max_row=4))
    data.add_chart(chart, "D2")
    data.add_image(Image(str(HERE.parent / "images" / "testcard.png")), "D20")
    book.create_sheet("Other")["A1"] = "keep me"
    sheet_chart = BarChart()
    sheet_chart.add_data(Reference(data, min_col=2, min_row=1, max_row=4), titles_from_data=True)
    book.create_chartsheet("Chart1").add_chart(sheet_chart)
    book.save(HERE / "chart_image.xlsx")


if __name__ == "__main__":
    assemble("handmade.xlsx", handmade())
    assemble("macro.xlsm", macro())
    assemble("pivot.xlsx", pivot())
    chart_image()
