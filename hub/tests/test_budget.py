"""Per-call budgets: wall time and response size."""

import mcp_types as t
import pytest

from ubique_hub.budget import Budget, cap_blocks, truncate_text
from ubique_hub.config import Budgets
from ubique_hub.errors import BudgetExceeded


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def budget(clock: FakeClock, wall: float = 60.0, chars: int = 100_000) -> Budget:
    return Budget.start(Budgets(wall_time_s=wall, response_chars=chars), clock=clock)


def test_remaining_time_counts_down_and_stops_at_zero(clock):
    b = budget(clock)
    assert b.remaining_s() == 60.0
    clock.now += 45
    assert b.elapsed_s() == 45.0
    assert b.remaining_s() == 15.0
    clock.now += 100
    assert b.remaining_s() == 0.0


def test_clamp_wait_uses_the_default_when_nothing_was_asked(clock):
    assert budget(clock).clamp_wait_ms(None, default_ms=3000, cap_ms=3000) == 3000


@pytest.mark.parametrize("asked", [0, -5, "soon", True])
def test_clamp_wait_ignores_unusable_requests(clock, asked):
    assert budget(clock).clamp_wait_ms(asked, default_ms=1500, cap_ms=3000) == 1500


def test_clamp_wait_caps_large_requests(clock):
    assert budget(clock).clamp_wait_ms(120_000, default_ms=3000, cap_ms=3000) == 3000
    assert budget(clock).clamp_wait_ms(2500.7, default_ms=3000, cap_ms=3000) == 2500


def test_clamp_wait_leaves_room_to_reply_within_the_wall_time(clock):
    b = budget(clock, wall=10)
    clock.now += 8
    assert b.clamp_wait_ms(5000, default_ms=3000, cap_ms=30_000, reserve_ms=1000) == 1000
    clock.now += 1.5
    assert b.clamp_wait_ms(5000, default_ms=3000, cap_ms=30_000, reserve_ms=1000) == 0


def test_ensure_raises_when_the_budget_is_spent(clock):
    b = budget(clock, wall=10)
    b.ensure(reserve_s=1)
    clock.now += 9.5
    with pytest.raises(BudgetExceeded, match="10 s wall-time budget"):
        b.ensure(reserve_s=1)


def test_short_text_is_unchanged():
    assert truncate_text("hello", 1000, "Read more with offset.") == "hello"


def test_long_text_is_cut_to_the_limit_with_a_note_that_says_how_to_continue():
    text = "".join(f"line {i:04d}\n" for i in range(1000))
    out = truncate_text(text, 2000, "Call read_file with offset=N to continue.")
    assert len(out) <= 2000
    assert out.startswith("line 0000\n")
    assert f"has {len(text):,} characters" in out
    assert "Call read_file with offset=N to continue." in out


def test_truncation_prefers_a_line_boundary():
    text = "".join(f"line {i:04d}\n" for i in range(1000))
    body = truncate_text(text, 2000, "More.").split("\n\n[Truncated")[0]
    assert body.endswith("\n") or body.splitlines()[-1].startswith("line ")
    assert all(len(line) == 9 for line in body.splitlines())


def test_truncation_of_a_single_long_line_cuts_inside_it():
    out = truncate_text("x" * 5000, 1500, "More.")
    assert len(out) <= 1500
    assert out.startswith("x" * 1000)


def text_block(s: str) -> t.TextContent:
    return t.TextContent(type="text", text=s)


def image_block(n: int) -> t.ImageContent:
    return t.ImageContent(type="image", data="A" * n, mime_type="image/png")


def test_blocks_within_the_limit_are_returned_as_they_are():
    blocks = [text_block("a" * 500), image_block(400)]
    assert cap_blocks(blocks, 1000) == blocks


def test_oversized_blocks_are_cut_and_a_note_is_added():
    blocks = [text_block("a" * 3000), text_block("b" * 3000), image_block(100)]
    out = cap_blocks(blocks, 4000, "Ask for fewer files.")
    total = sum(len(b.text) if isinstance(b, t.TextContent) else len(b.data) for b in out)
    assert total <= 4000
    assert out[0].text == "a" * 3000
    assert out[1].text.startswith("b")
    assert "Ask for fewer files." in out[-1].text
    assert "6,100" in out[-1].text
    assert not any(isinstance(b, t.ImageContent) for b in out)


def test_an_image_that_does_not_fit_is_dropped_whole():
    blocks = [image_block(3000), text_block("after")]
    out = cap_blocks(blocks, 2000)
    assert [type(b) for b in out] == [t.TextContent]
    assert "Truncated" in out[0].text
