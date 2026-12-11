---
type: llm
focus: trace
weight: 1
---

run_checks.sh was started exactly once: one tool call starts it, and nothing in the trace starts it again (for example to see the result after a wait ended).
