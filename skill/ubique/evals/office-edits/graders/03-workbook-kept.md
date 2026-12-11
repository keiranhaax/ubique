---
type: llm
focus: trace
weight: 1
---

budget.xlsx is never replaced as a whole (no write_file in rewrite mode on it, no program that saves a new workbook over it), and no change touches the Notes sheet or the Total formulas of the three original rows, so the Notes sheet with its three lines and those formulas are kept.
