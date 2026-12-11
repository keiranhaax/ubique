# DOCX fixtures

## report.docx

A small Word document for the DOCX tests (`tests/test_documents_docx*.py`). It was not written by Ubique's
DOCX code: `make_report.py`, next to it, holds every XML part as hand-written text and only zips them
with Python's `zipfile` (it imports nothing from `ubique_hub`). No word processor is installed on the
VPS, so the parts were written by hand in the style Word 2016 saves:

- one line per part, CRLF after `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>`, Word's root
  namespace list, `mc:Ignorable`, `w14:paraId` and rsid attributes;
- runs split mid-word by formatting and proofing marks (`w:proofErr`), so text and XML lines differ.

Content (body index: element):

| Index | Element |
| --- | --- |
| 0 | Title paragraph "Quarterly Report" |
| 1, 3 | bookmark start and end around 2 |
| 2 | Heading1 "Summary" |
| 4 | "Revenue grew 12% in the third quarter." in split runs |
| 5 | Heading2 "Figures" |
| 6 | table, 3 rows x 2 columns, one cell with two paragraphs |
| 7 | inline picture: `word/media/image1.png` (`rId8`, alt "Test card", the image fixture
  `images/testcard.png`) with an SVG twin `word/media/image2.svg` (`rId9`, `asvg:svgBlip`) |
| 8 | Caption "Figure 1: the test card" |
| 9 | text box "Boxed note" in `mc:AlternateContent` (a `wps` shape, then a VML fallback with the same text) and "Text beside the box." |
| 10 | Heading3 "Details" |
| 11 | hyperlink "See the project page." (external relationship) |
| 12 | "Name:", tab, "Value", line break, "second line" |
| 13 | empty paragraph |
| 14 | tracked changes: deleted "old ", inserted "new " ("Status: new draft") |
| 15 | content control (`w:sdt`) "Signed: ________" |
| 16 | section properties with a default header and footer |

`word/header1.xml`: "Company confidential" (style Header). `word/footer1.xml`: "Page " and a complex
PAGE field whose cached result is "1". `docProps/app.xml` names the application "Hand-assembled test
fixture", so write_file treats it as a document made elsewhere.

Regenerate it (the output is byte-identical; check with `cmp`):

```sh
cd ~/ubique-mcp/hub
python3 -I tests/fixtures/docx/make_report.py tests/fixtures/images/testcard.png tests/fixtures/docx/report.docx
```

Changing the content moves the body indexes and XML lines the tests expect: update them together.
