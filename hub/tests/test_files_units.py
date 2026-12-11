"""Unit tests for the pure helpers behind the file tools (paging, budget sharing, parsing)."""

import pytest

from ubique_hub.errors import AgentProtocolError, ToolInputError
from ubique_hub.files_common import count_lines, whole_number
from ubique_hub.files_multi import render_multiple
from ubique_hub.files_pages import (
    FileRead,
    Page,
    fit,
    parse_page,
    range_room,
    render_range,
    render_read,
    render_section,
    render_tail,
    share,
)
from ubique_hub.files_render import parse_near_miss, render_info, render_listing
from ubique_hub.files_web import Fetched, body_text, parse_fetch


def render_files(items, limit: int) -> str:
    """read_multiple_files' reply for text files only: one text block."""
    blocks = render_multiple(items, limit)
    assert len(blocks) == 1
    return blocks[0].text


# --- files_common ----------------------------------------------------------------------------------


@pytest.mark.parametrize(("text", "lines"), [("", 0), ("a", 1), ("a\n", 1), ("a\nb", 2), ("a\nb\n", 2), ("\n\n", 2)])
def test_count_lines_counts_like_an_editor(text, lines):
    assert count_lines(text) == lines


def test_whole_number_accepts_whole_values_and_refuses_the_rest():
    assert whole_number("n", 3) == 3
    assert whole_number("n", -4.0) == -4
    assert whole_number("n", 1, minimum=1) == 1
    for bad in (1.5, float("inf"), float("nan")):
        with pytest.raises(ToolInputError, match="n must be a whole number"):
            whole_number("n", bad)
    with pytest.raises(ToolInputError, match="n must be at least 1, not 0"):
        whole_number("n", 0, minimum=1)


# --- files_pages -----------------------------------------------------------------------------------


def test_share_gives_small_items_all_they_need_and_splits_the_rest():
    assert share([10, 1000, 1000], 610) == [10, 300, 300]
    assert share([100, 100], 1000) == [100, 100]
    assert share([500, 500, 500], 900) == [300, 300, 300]
    assert share([5, 5], 0) == [0, 0]
    assert share([5, 5], -50) == [0, 0]
    assert share([], 100) == []


def test_fit_keeps_whole_lines_from_the_start_or_the_end():
    lines = ["aaaa", "bbbb", "cccc"]
    assert fit(lines, 9).lines == ["aaaa", "bbbb"]
    assert fit(lines, 14).lines == lines
    assert fit(lines, 9, keep_end=True).lines == ["bbbb", "cccc"]
    assert not fit(lines, 9).partial


def test_fit_cuts_a_single_line_that_does_not_fit():
    head = fit(["abcdefgh", "x"], 3)
    assert head.lines == ["abc"] and head.partial
    tail = fit(["x", "abcdefgh"], 3, keep_end=True)
    assert tail.lines == ["fgh"] and tail.partial


def test_fit_with_no_room_keeps_nothing():
    fitted = fit(["abc"], 0)
    assert fitted.lines == [] and not fitted.partial
    assert fit([], 10).lines == []


def test_parse_page_refuses_a_reply_without_its_fields():
    page = parse_page("dev", {"content": "a\nb", "startLine": 2, "linesRead": 2, "totalLines": 9})
    assert page == Page("a\nb", 2, 2, 9)
    assert not page.truncated
    cut = parse_page("dev", {"content": "", "startLine": 0, "linesRead": 0, "totalLines": 1, "truncated": True})
    assert cut == Page("", 0, 0, 1, truncated=True)
    assert page.lines == ["a", "b"]
    assert Page("", 0, 0, 0).lines == []
    with pytest.raises(AgentProtocolError, match="read_text"):
        parse_page("dev", {"content": "a"})
    with pytest.raises(AgentProtocolError):
        parse_page("dev", {"content": "a", "startLine": None, "linesRead": 1, "totalLines": 1})


def test_render_range_without_cuts_has_no_footer():
    parts = render_range(Page("a\nb", 0, 2, 5), room=100, limit=1000, reader="read_file", path="/f")
    assert parts == ["[Reading 2 lines from start (total: 5 lines, 3 remaining)]", "a\nb"]


def test_render_range_past_the_end_of_an_empty_file():
    [header] = render_range(Page("", 3, 0, 0), room=100, limit=1000, reader="read_file", path="/f")
    assert header.startswith("[Offset 3 is past the end of the file, which has 0 lines.")


def test_render_tail_names_the_earlier_lines_after_a_partial_cut():
    parts = render_tail(Page("one\n" + "x" * 50, 7, 2, 9), room=10, limit=1000, path="/my file")
    assert parts[1] == "x" * 10
    assert "Line 8 does not fit in this response (limit 1,000 characters); only its last 10 characters" in parts[2]
    assert "sed -n '9p' '/my file' | cut -c1-10." in parts[2]
    assert parts[2].endswith("Read the earlier lines with offset=7, length=1.]")


def test_a_line_over_the_device_limit_in_a_section_without_room_still_names_a_sensible_command():
    item = FileRead("/f", page=Page("", 0, 0, 1, truncated=True))
    text = render_section(item, room=0, limit=1000)
    assert "Line 0 is longer than the device's limit of 4 MiB for one read" in text
    assert "sed -n '1p' /f | cut -c1-1000." in text


LONG_PATH = "/" + "p" * 300 + "/it's here.txt"
FAR, TOTAL = 10**12, 10**13


@pytest.mark.parametrize("limit", [1000, 5000, 150_000])
@pytest.mark.parametrize(
    "page",
    [
        Page("x" * 200_000, FAR, 1, TOTAL),
        Page("x" * 200_000 + "\nx", FAR, 2, TOTAL),
        Page("\n".join(["y" * 30] * 9000), FAR, 9000, TOTAL),
        Page("", FAR, 0, TOTAL, truncated=True),
        Page("a\nb", FAR, 2, TOTAL, truncated=True),
        Page("a\n" + "x" * 200_000, FAR, 2, TOTAL, truncated=True),
        Page("", TOTAL + 5, 0, TOTAL),
    ],
    ids=["long-line", "long-first", "many", "device-long", "device-stop", "device-and-long", "past-end"],
)
def test_reads_fit_the_limit_with_their_longest_notes(page, limit):
    assert len(render_read(page, offset=page.start_line, limit=limit, path=LONG_PATH)) <= limit
    assert len(render_read(page, offset=-page.lines_read, limit=limit, path=LONG_PATH)) <= limit
    assert len(render_files([FileRead(LONG_PATH, page=page)], limit * 2)) <= limit * 2


def test_a_page_that_fits_is_shown_whole_and_a_short_first_line_keeps_more_room():
    page = Page("a\nb", 0, 2, 2)
    whole = "[Reading 2 lines from start (total: 2 lines, 0 remaining)]\n\na\nb"
    assert render_read(page, offset=0, limit=1000, path="/f") == whole
    lines = Page("\n".join(["z" * 20] * 100), 0, 100, 100)
    short_first = range_room(lines, 1000, 1000, "read_file", "/f")
    long_first = range_room(Page("z" * 3000, 0, 1, 1), 1000, 1000, "read_file", "/f")
    assert short_first > long_first > 0


def test_render_files_counts_failures_and_keeps_errors_whole():
    files = [FileRead("/a", page=Page("hello", 0, 1, 1)), FileRead("/b", error="boom")]
    text = render_files(files, limit=1000)
    assert text == (
        "Read 1 of 2 files; 1 failed.\n\n"
        "--- /a ---\n[Reading 1 lines from start (total: 1 lines, 0 remaining)]\nhello\n\n"
        "--- /b ---\nError: boom"
    )
    assert render_files([files[0]], limit=1000).startswith("Read 1 of 1 files.\n\n")


# --- files_web -------------------------------------------------------------------------------------


def fetched(**fields) -> Fetched:
    base = dict(url="u", final_url="u", status=200, content_type="", text=None, data=b"", size=0, truncated=False)
    return Fetched(**(base | fields))


def test_body_text_prefers_the_agents_text_and_decodes_text_like_bytes():
    assert body_text(fetched(text="hi")) == "hi"
    assert body_text(fetched()) == ""
    assert body_text(fetched(data="café".encode())) == "café"
    assert body_text(fetched(data="café".encode()[:-1])) == "caf�"
    assert body_text(fetched(data=b"\xe9t\xe9 en latin-1", content_type="text/html; charset=iso-8859-1")) == (
        "�t� en latin-1"
    )


def test_body_text_refuses_binary():
    assert body_text(fetched(data=b"ab\x00cd")) is None
    assert body_text(fetched(data=b"\xff\xfe\xfd binary but no NUL bytes at all")) is None


def test_parse_fetch_decodes_base64_data_and_refuses_bad_replies():
    reply = {"url": "u", "finalUrl": "v", "status": 200, "contentType": "x/y", "data": "AAE=", "size": 2}
    got = parse_fetch("dev", reply)
    assert got.data == b"\x00\x01" and got.final_url == "v" and got.text is None and not got.truncated
    with pytest.raises(AgentProtocolError, match="fetch"):
        parse_fetch("dev", {"url": "u"})
    with pytest.raises(AgentProtocolError, match="fetch"):
        parse_fetch("dev", reply | {"data": "not base64!"})


# --- files_render ----------------------------------------------------------------------------------


def test_parse_near_miss_handles_missing_results():
    assert parse_near_miss(None) is None
    assert parse_near_miss({"found": 0}) is None
    near = parse_near_miss({"nearMiss": {"line": 4, "similarity": 0.91, "found": "x", "diff": "{-a-}"}})
    assert (near.line, near.similarity, near.found, near.diff) == (4, 0.91, "x", "{-a-}")


def test_render_listing_notes_the_agents_entry_limit():
    text = render_listing("/r", [{"path": "a", "kind": "FILE"}], depth=2, truncated=True)
    assert text == (
        "[FILE] a\n[NOTE] the device stopped listing at its entry limit; list a subdirectory or use a smaller depth"
    )


def test_render_info_keeps_a_fixed_order_and_skips_missing_facts():
    info = {"path": "/p", "type": "symlink", "size": 3, "mode": "0777", "permissions": "Lrwxrwxrwx", "modified": "m"}
    assert render_info(info) == "path: /p\ntype: symlink\nsize: 3\nmodified: m\npermissions: 0777 (Lrwxrwxrwx)"
    assert render_info(info, ["sheets: x"]).endswith("permissions: 0777 (Lrwxrwxrwx)\nsheets: x")
