"""Per-call budgets: a wall-time limit and a response-size limit.

The pipeline starts one Budget per tool call and hands it to the tool as `call.budget`. Tools use it to
size the waits they ask the agent for (`clamp_wait_ms`) and to trim their own output with a
tool-specific continuation hint (`truncate_text`). The pipeline also caps every response with
`cap_blocks` as a safety net, and cancels a tool that runs past the wall time.
"""

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import mcp_types as t

from ubique_hub.config import Budgets
from ubique_hub.errors import BudgetExceeded

DEFAULT_RESERVE_MS = 1000
"""Time clamp_wait_ms leaves for the round trip to the agent and for building the reply."""

GENERIC_CONTINUE = (
    "Ask for a smaller piece to see the rest: use offset/length, a narrower path or pattern, or fewer files."
)

ContentBlock = t.TextContent | t.ImageContent | t.AudioContent | t.EmbeddedResource | t.ResourceLink


@dataclass
class Budget:
    wall_time_s: float
    response_chars: int
    clock: Callable[[], float] = field(default=time.monotonic, repr=False)
    started: float = 0.0

    @classmethod
    def start(cls, budgets: Budgets, clock: Callable[[], float] = time.monotonic) -> "Budget":
        return cls(budgets.wall_time_s, budgets.response_chars, clock, clock())

    def elapsed_s(self) -> float:
        return self.clock() - self.started

    def remaining_s(self) -> float:
        """Seconds left before the call must have answered; never negative."""
        return max(0.0, self.wall_time_s - self.elapsed_s())

    def clamp_wait_ms(
        self, requested: Any, *, default_ms: int, cap_ms: int, reserve_ms: int = DEFAULT_RESERVE_MS
    ) -> int:
        """How long to let the agent wait: the requested value (or default_ms when it is missing or not
        a positive number), at most cap_ms, and never so long that the call would overrun its budget."""
        wait = requested if _positive_number(requested) else default_ms
        room = self.remaining_s() * 1000 - reserve_ms
        return int(max(0, min(wait, cap_ms, room)))

    def ensure(self, reserve_s: float = 0.0) -> None:
        """Raise BudgetExceeded unless more than reserve_s seconds are left."""
        if self.remaining_s() <= reserve_s:
            raise self.exceeded()

    def exceeded(self) -> BudgetExceeded:
        return BudgetExceeded(
            f"This call used its {self.wall_time_s:g} s wall-time budget. "
            "Split the work into smaller calls, or run it as a process and read its output later."
        )


def _positive_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def truncation_note(total: int, limit: int, how_to_continue: str) -> str:
    return (
        f"[Truncated by the Ubique hub: the full response has {total:,} characters and the limit is "
        f"{limit:,} per call. {how_to_continue}]"
    )


def truncate_text(text: str, limit: int, how_to_continue: str = GENERIC_CONTINUE) -> str:
    """Return text unchanged when it fits in limit characters. Otherwise cut it, at a line break when
    one is near the end, and append a note saying how much there was and how to read the rest. The
    result, note included, is at most limit characters."""
    if len(text) <= limit:
        return text
    note = truncation_note(len(text), limit, how_to_continue)
    return _cut(text, max(0, limit - len(note) - 2)) + "\n\n" + note


def _cut(text: str, room: int) -> str:
    newline = text.rfind("\n", 0, room)
    return text[: newline + 1] if newline >= room // 2 else text[:room]


def block_size(block: ContentBlock) -> int:
    """Characters a content block costs: text length, base64 length for images and audio."""
    if isinstance(block, t.TextContent):
        return len(block.text)
    if isinstance(block, (t.ImageContent, t.AudioContent)):
        return len(block.data)
    return len(block.model_dump_json())


def cap_blocks(
    blocks: Sequence[ContentBlock], limit: int, how_to_continue: str = GENERIC_CONTINUE
) -> list[ContentBlock]:
    """Keep blocks in order while they fit in limit characters, cut the first text block that does not
    fit, drop the rest, and add a truncation note. Blocks that fit are returned unchanged."""
    total = sum(block_size(b) for b in blocks)
    if total <= limit:
        return list(blocks)
    note = truncation_note(total, limit, how_to_continue)
    room = limit - len(note)
    out: list[ContentBlock] = []
    for block in blocks:
        size = block_size(block)
        if size > room:
            out.extend(_partial(block, room))
            break
        out.append(block)
        room -= size
    out.append(t.TextContent(type="text", text=note))
    return out


def _partial(block: ContentBlock, room: int) -> list[ContentBlock]:
    if isinstance(block, t.TextContent) and room > 0:
        return [t.TextContent(type="text", text=_cut(block.text, room))]
    return []
