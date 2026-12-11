# Excel fixtures

Built by `build_fixtures.py` in this directory (run from `hub/`:
`uv run python tests/fixtures/excel/build_fixtures.py`). No personal data.

- `handmade.xlsx`: assembled part by part with zipfile from XML modelled on Excel 2016's output, no
  spreadsheet library involved. Three sheets: "Sales" (a merged title A1:C1, the table SalesTable on A2:D5, a
  shared formula D3:D5 and SUM/concatenation formulas with cached values, a #DIV/0! error, a boolean, an
  inline string, rich text, a styled empty row 8 and cell B10 past the data, a dimension that claims
  A1:F10), "Dates" (a date, a date-time, a time, a duration, a text that looks like a date, a phonetic
  string, a text starting with "=") and "Notes" (hidden; rows and cells without `r` attributes). Shared
  strings, styles with built-in and custom date formats, calcChain.xml and a defined name.
- `macro.xlsm`: assembled the same way: one sheet, the macro-enabled workbook content type, and
  `xl/vbaProject.bin`, a placeholder (an OLE header and a line of text, not real VBA) so tests can check
  that the macro part survives byte for byte.
- `pivot.xlsx`: assembled the same way: a "Data" sheet and a "Report" sheet holding the pivot table
  FruitPivot at A3:B5, with its pivot cache definition and records.
- `chart_image.xlsx`: made with openpyxl 3.1.5: sheet "Data" with a bar chart and the PNG
  `../images/testcard.png` anchored on it, sheet "Other", and the chart sheet "Chart1".
