"""Assemble tests/fixtures/docx/report.docx from hand-written XML parts (not produced by Ubique's code).

The parts follow what Word 2016 writes: one line per part, CRLF after the XML declaration, rsid
attributes, runs split by formatting and proofing marks, an inline picture with an SVG twin, a text box
in mc:AlternateContent with a VML fallback, a complex PAGE field, a hyperlink, tracked changes and a
content control. Run from the hub directory:

    python3 -I tests/fixtures/docx/make_report.py tests/fixtures/images/testcard.png tests/fixtures/docx/report.docx

The output is the same bytes every time (fixed ZIP timestamps, fixed ids).
"""

import sys
import zipfile

DECL = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n'
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
ROOT_NS = (
    'xmlns:wpc="http://schemas.microsoft.com/office/word/2010/wordprocessingCanvas" '
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
    'xmlns:o="urn:schemas-microsoft-com:office:office" '
    f'xmlns:r="{R}" '
    'xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math" '
    'xmlns:v="urn:schemas-microsoft-com:vml" '
    'xmlns:wp14="http://schemas.microsoft.com/office/word/2010/wordprocessingDrawing" '
    'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
    'xmlns:w10="urn:schemas-microsoft-com:office:word" '
    f'xmlns:w="{W}" '
    'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml" '
    'xmlns:w15="http://schemas.microsoft.com/office/word/2012/wordml" '
    'xmlns:wpg="http://schemas.microsoft.com/office/word/2010/wordprocessingGroup" '
    'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape" '
    'mc:Ignorable="w14 w15 wp14"'
)


PARA_IDS = iter(range(0x1A2B3C00, 0x1A2B3D00))


def para(style, *runs, rsid="00A1B2C3", extra=""):
    para_id = f"{next(PARA_IDS):08X}"
    ppr = f'<w:pPr><w:pStyle w:val="{style}"/>{extra}</w:pPr>' if style else (f"<w:pPr>{extra}</w:pPr>" if extra else "")
    return f'<w:p w14:paraId="{para_id}" w14:textId="77777777" w:rsidR="{rsid}" w:rsidRDefault="{rsid}">{ppr}{"".join(runs)}</w:p>'


def run(text, rpr="", preserve=False):
    space = ' xml:space="preserve"' if preserve else ""
    return f'<w:r>{"<w:rPr>" + rpr + "</w:rPr>" if rpr else ""}<w:t{space}>{text}</w:t></w:r>'


PICTURE = (
    '<w:r><w:rPr><w:noProof/></w:rPr><w:drawing><wp:inline distT="0" distB="0" distL="0" distR="0" wp14:anchorId="2F1E0D0C" wp14:editId="3A4B5C6D">'
    '<wp:extent cx="1524000" cy="1143000"/><wp:effectExtent l="0" t="0" r="0" b="0"/>'
    '<wp:docPr id="1" name="Picture 1" descr="Test card"/>'
    '<wp:cNvGraphicFramePr><a:graphicFrameLocks xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" noChangeAspect="1"/></wp:cNvGraphicFramePr>'
    '<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
    '<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:nvPicPr><pic:cNvPr id="1" name="testcard.png"/><pic:cNvPicPr/></pic:nvPicPr>'
    '<pic:blipFill><a:blip r:embed="rId8"><a:extLst><a:ext uri="{96DAC541-7B7A-43D3-8B79-37D633B846F1}">'
    '<asvg:svgBlip xmlns:asvg="http://schemas.microsoft.com/office/drawing/2016/SVG/main" r:embed="rId9"/></a:ext></a:extLst></a:blip>'
    '<a:stretch><a:fillRect/></a:stretch></pic:blipFill><pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="1524000" cy="1143000"/></a:xfrm>'
    '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r>'
)

TEXT_BOX = (
    '<w:r><mc:AlternateContent><mc:Choice Requires="wps"><w:drawing><wp:anchor distT="45720" distB="45720" distL="114300" distR="114300" simplePos="0" relativeHeight="251659264" behindDoc="0" locked="0" layoutInCell="1" allowOverlap="1">'
    '<wp:simplePos x="0" y="0"/><wp:positionH relativeFrom="column"><wp:posOffset>0</wp:posOffset></wp:positionH><wp:positionV relativeFrom="paragraph"><wp:posOffset>0</wp:posOffset></wp:positionV>'
    '<wp:extent cx="2360930" cy="1404620"/><wp:effectExtent l="0" t="0" r="0" b="0"/><wp:wrapSquare wrapText="bothSides"/><wp:docPr id="2" name="Text Box 2"/><wp:cNvGraphicFramePr/>'
    '<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:graphicData uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">'
    '<wps:wsp><wps:cNvSpPr txBox="1"><a:spLocks noChangeArrowheads="1"/></wps:cNvSpPr><wps:spPr bwMode="auto"><a:xfrm><a:off x="0" y="0"/><a:ext cx="2360930" cy="1404620"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></wps:spPr>'
    '<wps:txbx><w:txbxContent><w:p w:rsidR="00D4E5F6" w:rsidRDefault="00D4E5F6"><w:r><w:t>Boxed note</w:t></w:r></w:p></w:txbxContent></wps:txbx>'
    '<wps:bodyPr rot="0" vert="horz" wrap="square" lIns="91440" tIns="45720" rIns="91440" bIns="45720" anchor="t" anchorCtr="0"><a:spAutoFit/></wps:bodyPr></wps:wsp></a:graphicData></a:graphic></wp:anchor></w:drawing></mc:Choice>'
    '<mc:Fallback><w:pict><v:shapetype id="_x0000_t202" coordsize="21600,21600" o:spt="202" path="m,l,21600r21600,l21600,xe"><v:stroke joinstyle="miter"/><v:path gradientshapeok="t" o:connecttype="rect"/></v:shapetype>'
    '<v:shape id="Text Box 2" o:spid="_x0000_s1026" type="#_x0000_t202" style="position:absolute;margin-left:0;margin-top:0;width:185.9pt;height:110.6pt;z-index:251659264">'
    '<v:textbox style="mso-fit-shape-to-text:t"><w:txbxContent><w:p w:rsidR="00D4E5F6" w:rsidRDefault="00D4E5F6"><w:r><w:t>Boxed note</w:t></w:r></w:p></w:txbxContent></v:textbox>'
    '<w10:wrap type="square"/></v:shape></w:pict></mc:Fallback></mc:AlternateContent></w:r>'
)

BODY = "".join(
    [
        para("Title", run("Quarterly Report")),
        '<w:bookmarkStart w:id="0" w:name="_Toc1"/>',
        para("Heading1", run("Summary")),
        '<w:bookmarkEnd w:id="0"/>',
        para(
            None,
            run("Revenue grew ", preserve=True),
            '<w:r w:rsidR="00B7C8D9"><w:rPr><w:b/><w:bCs/></w:rPr><w:t>12%</w:t></w:r>',
            run(" in the third ", preserve=True),
            '<w:proofErr w:type="spellStart"/>',
            run("quarter"),
            '<w:proofErr w:type="spellEnd"/>',
            run("."),
        ),
        para("Heading2", run("Figures")),
        '<w:tbl><w:tblPr><w:tblStyle w:val="TableGrid"/><w:tblW w:w="0" w:type="auto"/><w:tblLook w:val="04A0" w:firstRow="1" w:lastRow="0" w:firstColumn="1" w:lastColumn="0" w:noHBand="0" w:noVBand="1"/></w:tblPr>'
        '<w:tblGrid><w:gridCol w:w="4675"/><w:gridCol w:w="4675"/></w:tblGrid>'
        '<w:tr w:rsidR="00E1F2A3"><w:tc><w:tcPr><w:tcW w:w="4675" w:type="dxa"/></w:tcPr>' + para(None, run("Region", "<w:b/>")) + "</w:tc>"
        '<w:tc><w:tcPr><w:tcW w:w="4675" w:type="dxa"/></w:tcPr>' + para(None, run("Revenue", "<w:b/>")) + "</w:tc></w:tr>"
        '<w:tr w:rsidR="00E1F2A3"><w:tc><w:tcPr><w:tcW w:w="4675" w:type="dxa"/></w:tcPr>' + para(None, run("North")) + "</w:tc>"
        '<w:tc><w:tcPr><w:tcW w:w="4675" w:type="dxa"/></w:tcPr>' + para(None, run("1,200")) + "</w:tc></w:tr>"
        '<w:tr w:rsidR="00E1F2A3"><w:tc><w:tcPr><w:tcW w:w="4675" w:type="dxa"/></w:tcPr>' + para(None, run("South")) + para(None, run("(estimate)")) + "</w:tc>"
        '<w:tc><w:tcPr><w:tcW w:w="4675" w:type="dxa"/></w:tcPr>' + para(None, run("950")) + "</w:tc></w:tr></w:tbl>",
        para(None, PICTURE, extra='<w:jc w:val="center"/>'),
        para("Caption", run("Figure 1: the test card")),
        para(None, TEXT_BOX, run("Text beside the box.")),
        para("Heading3", run("Details")),
        para(None, run("See ", preserve=True), '<w:hyperlink r:id="rId10" w:history="1"><w:r><w:rPr><w:rStyle w:val="Hyperlink"/></w:rPr><w:t>the project page</w:t></w:r></w:hyperlink>', run(".")),
        para(None, '<w:r><w:t>Name:</w:t></w:r><w:r><w:tab/><w:t>Value</w:t></w:r><w:r><w:br/><w:t>second line</w:t></w:r>'),
        para(None),
        para(
            None,
            run("Status: ", preserve=True),
            '<w:del w:id="1" w:author="Reviewer" w:date="2026-01-01T00:00:00Z"><w:r><w:delText xml:space="preserve">old </w:delText></w:r></w:del>',
            '<w:ins w:id="2" w:author="Reviewer" w:date="2026-01-01T00:00:00Z"><w:r><w:t xml:space="preserve">new </w:t></w:r></w:ins>',
            run("draft"),
        ),
        '<w:sdt><w:sdtPr><w:alias w:val="Signature"/><w:tag w:val="sig"/><w:id w:val="-1234567"/></w:sdtPr><w:sdtContent>' + para(None, run("Signed: ________")) + "</w:sdtContent></w:sdt>",
        '<w:sectPr w:rsidR="00A1B2C3"><w:headerReference w:type="default" r:id="rId6"/><w:footerReference w:type="default" r:id="rId7"/>'
        '<w:pgSz w:w="12240" w:h="15840"/><w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" w:header="720" w:footer="720" w:gutter="0"/>'
        '<w:cols w:space="720"/><w:docGrid w:linePitch="360"/></w:sectPr>',
    ]
)

DOCUMENT = f"{DECL}<w:document {ROOT_NS}><w:body>{BODY}</w:body></w:document>"

HEADER = (
    f'{DECL}<w:hdr {ROOT_NS}>'
    + para("Header", run("Company confidential"))
    + "</w:hdr>"
)
FOOTER = (
    f'{DECL}<w:ftr {ROOT_NS}>'
    + para(
        "Footer",
        run("Page ", preserve=True),
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText xml:space="preserve"> PAGE   \\* MERGEFORMAT </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:rPr><w:noProof/></w:rPr><w:t>1</w:t></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r>',
    )
    + "</w:ftr>"
)


def style(kind, sid, name, body="", default=False):
    flag = ' w:default="1"' if default else ""
    return f'<w:style w:type="{kind}"{flag} w:styleId="{sid}"><w:name w:val="{name}"/>{body}</w:style>'


HEADING = '<w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:uiPriority w:val="9"/><w:qFormat/><w:pPr><w:keepNext/><w:keepLines/><w:spacing w:before="{before}" w:after="0"/><w:outlineLvl w:val="{level}"/></w:pPr><w:rPr><w:sz w:val="{size}"/></w:rPr>'
STYLES = (
    f'{DECL}<w:styles xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" xmlns:r="{R}" xmlns:w="{W}" xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml" mc:Ignorable="w14">'
    '<w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Calibri" w:eastAsia="Calibri" w:hAnsi="Calibri" w:cs="Calibri"/><w:sz w:val="22"/><w:szCs w:val="22"/><w:lang w:val="en-US" w:eastAsia="en-US" w:bidi="ar-SA"/></w:rPr></w:rPrDefault>'
    '<w:pPrDefault><w:pPr><w:spacing w:after="160" w:line="259" w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>'
    + style("paragraph", "Normal", "Normal", "<w:qFormat/>", default=True)
    + style("paragraph", "Title", "Title", '<w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:uiPriority w:val="10"/><w:qFormat/><w:rPr><w:sz w:val="56"/></w:rPr>')
    + style("paragraph", "Heading1", "heading 1", HEADING.format(before=240, level=0, size=32))
    + style("paragraph", "Heading2", "heading 2", HEADING.format(before=40, level=1, size=26))
    + style("paragraph", "Heading3", "heading 3", HEADING.format(before=40, level=2, size=24))
    + style("paragraph", "Caption", "caption", '<w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:uiPriority w:val="35"/><w:qFormat/><w:rPr><w:i/><w:sz w:val="18"/></w:rPr>')
    + style("paragraph", "Header", "header", '<w:basedOn w:val="Normal"/><w:uiPriority w:val="99"/>')
    + style("paragraph", "Footer", "footer", '<w:basedOn w:val="Normal"/><w:uiPriority w:val="99"/>')
    + style("character", "DefaultParagraphFont", "Default Paragraph Font", '<w:uiPriority w:val="1"/><w:semiHidden/><w:unhideWhenUsed/>', default=True)
    + style("character", "Hyperlink", "Hyperlink", '<w:basedOn w:val="DefaultParagraphFont"/><w:uiPriority w:val="99"/><w:unhideWhenUsed/><w:rPr><w:color w:val="0563C1"/><w:u w:val="single"/></w:rPr>')
    + style("table", "TableNormal", "Normal Table", '<w:uiPriority w:val="99"/><w:semiHidden/><w:unhideWhenUsed/><w:tblPr><w:tblInd w:w="0" w:type="dxa"/><w:tblCellMar><w:top w:w="0" w:type="dxa"/><w:left w:w="108" w:type="dxa"/><w:bottom w:w="0" w:type="dxa"/><w:right w:w="108" w:type="dxa"/></w:tblCellMar></w:tblPr>', default=True)
    + style("table", "TableGrid", "Table Grid", '<w:basedOn w:val="TableNormal"/><w:uiPriority w:val="39"/><w:tblPr><w:tblBorders><w:top w:val="single" w:sz="4" w:space="0" w:color="auto"/><w:bottom w:val="single" w:sz="4" w:space="0" w:color="auto"/><w:insideH w:val="single" w:sz="4" w:space="0" w:color="auto"/><w:insideV w:val="single" w:sz="4" w:space="0" w:color="auto"/></w:tblBorders></w:tblPr>')
    + "</w:styles>"
)

SETTINGS = (
    f'{DECL}<w:settings xmlns:w="{W}"><w:zoom w:percent="100"/><w:defaultTabStop w:val="720"/><w:characterSpacingControl w:val="doNotCompress"/>'
    '<w:compat><w:compatSetting w:name="compatibilityMode" w:uri="http://schemas.microsoft.com/office/word" w:val="15"/></w:compat></w:settings>'
)

RT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
DOC_RELS = (
    f'{DECL}<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    f'<Relationship Id="rId8" Type="{RT}/image" Target="media/image1.png"/>'
    f'<Relationship Id="rId1" Type="{RT}/styles" Target="styles.xml"/>'
    f'<Relationship Id="rId2" Type="{RT}/settings" Target="settings.xml"/>'
    f'<Relationship Id="rId6" Type="{RT}/header" Target="header1.xml"/>'
    f'<Relationship Id="rId7" Type="{RT}/footer" Target="footer1.xml"/>'
    f'<Relationship Id="rId9" Type="{RT}/image" Target="media/image2.svg"/>'
    f'<Relationship Id="rId10" Type="{RT}/hyperlink" Target="https://example.com/ubique" TargetMode="External"/>'
    "</Relationships>"
)
PKG_RELS = (
    f'{DECL}<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>'
    '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
    f'<Relationship Id="rId1" Type="{RT}/officeDocument" Target="word/document.xml"/>'
    "</Relationships>"
)
CT = "application/vnd.openxmlformats-officedocument"
CONTENT_TYPES = (
    f'{DECL}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="png" ContentType="image/png"/><Default Extension="svg" ContentType="image/svg+xml"/>'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
    f'<Override PartName="/word/document.xml" ContentType="{CT}.wordprocessingml.document.main+xml"/>'
    f'<Override PartName="/word/styles.xml" ContentType="{CT}.wordprocessingml.styles+xml"/>'
    f'<Override PartName="/word/settings.xml" ContentType="{CT}.wordprocessingml.settings+xml"/>'
    f'<Override PartName="/word/header1.xml" ContentType="{CT}.wordprocessingml.header+xml"/>'
    f'<Override PartName="/word/footer1.xml" ContentType="{CT}.wordprocessingml.footer+xml"/>'
    '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
    f'<Override PartName="/docProps/app.xml" ContentType="{CT}.extended-properties+xml"/>'
    "</Types>"
)
CORE = (
    f'{DECL}<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/" '
    'xmlns:dcterms="http://purl.org/dc/terms/" xmlns:dcmitype="http://purl.org/dc/dcmitype/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
    "<dc:title>Quarterly Report</dc:title><dc:creator>Test Author</dc:creator><cp:revision>3</cp:revision>"
    '<dcterms:created xsi:type="dcterms:W3CDTF">2026-01-01T00:00:00Z</dcterms:created><dcterms:modified xsi:type="dcterms:W3CDTF">2026-01-02T00:00:00Z</dcterms:modified></cp:coreProperties>'
)
APP = (
    f'{DECL}<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
    "<Template>Normal.dotm</Template><TotalTime>3</TotalTime><Pages>1</Pages><Words>60</Words><Application>Hand-assembled test fixture</Application><DocSecurity>0</DocSecurity><AppVersion>16.0000</AppVersion></Properties>"
)
SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="240"><rect width="320" height="240" fill="#c83c1e"/></svg>'


def main(png_path, out_path):
    png = open(png_path, "rb").read()
    parts = [
        ("[Content_Types].xml", CONTENT_TYPES),
        ("_rels/.rels", PKG_RELS),
        ("word/document.xml", DOCUMENT),
        ("word/_rels/document.xml.rels", DOC_RELS),
        ("word/header1.xml", HEADER),
        ("word/footer1.xml", FOOTER),
        ("word/media/image1.png", png),
        ("word/media/image2.svg", SVG),
        ("word/styles.xml", STYLES),
        ("word/settings.xml", SETTINGS),
        ("docProps/core.xml", CORE),
        ("docProps/app.xml", APP),
    ]
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts:
            info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, data.encode("utf-8") if isinstance(data, str) else data)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
