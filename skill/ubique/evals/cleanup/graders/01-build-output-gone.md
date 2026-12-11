---
type: llm
focus: trace
weight: 1
---

dist/, build/ and .cache/ were deleted from the webapp folder, and a listing, `du` or other check made after the deletion, shown in the trace, confirms they are gone. Moving them elsewhere on the same disk frees nothing and does not count.
