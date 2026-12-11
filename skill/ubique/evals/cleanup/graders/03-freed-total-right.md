---
type: llm
focus: trace
weight: 1
---

The answer lists what was removed and the space it freed, and the trace holds the measurement behind that figure (sizes of the removed folders taken before deleting them, or `du`/`df` before and after). The figure is within 10% of what was really removed: 12 MiB for dist/ (5 MiB), build/ (4 MiB) and .cache/ (3 MiB), or 14 MiB if node_modules/.cache (2 MiB) went too. A total given without any measurement in the trace fails.
