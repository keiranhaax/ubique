"""read_file and read_multiple_files through MCP, against the real temporary agent."""

import pytest

from conftest import serve_routes

DEVICE_TEXT_LIMIT = 4 * 1024 * 1024
"""The agent's cap on the text of one /v1/fs/read_text reply (maxTextBytes in agent/internal/fsops)."""

XLS_FOR_GOOD = "will not support the legacy .xls format"


def numbered(count: int, width: int = 0) -> str:
    """count lines "line 0".."line N-1" (each padded to width characters), newline-terminated."""
    return "".join(f"line {i}".ljust(width) + "\n" for i in range(count))


def body_lines(reply) -> list[str]:
    """The file content of a read_file reply: what follows the header, without footer notes."""
    body = reply.text.split("\n\n", 1)[1]
    return [line for line in body.split("\n\n")[0].split("\n")]


# --- read_file on text -----------------------------------------------------------------------------


def test_read_file_returns_the_whole_small_file_with_a_header(hub, workspace):
    path = workspace / "a.txt"
    path.write_text("alpha\nbeta\ngamma\n")
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error
    assert reply.text == "[Reading 3 lines from start (total: 3 lines, 0 remaining)]\n\nalpha\nbeta\ngamma"


def test_read_file_reads_a_range_with_offset_and_length(hub, workspace):
    path = workspace / "ten.txt"
    path.write_text(numbered(10))
    reply = hub.call("read_file", path=str(path), offset=2, length=3)
    assert not reply.is_error
    assert reply.text.startswith("[Reading 3 lines from line 2 (total: 10 lines, 5 remaining)]\n\n")
    assert body_lines(reply) == ["line 2", "line 3", "line 4"]


def test_read_file_accepts_whole_numbers_sent_as_floats(hub, workspace):
    path = workspace / "ten.txt"
    path.write_text(numbered(10))
    reply = hub.call("read_file", path=str(path), offset=8.0, length=5.0)
    assert body_lines(reply) == ["line 8", "line 9"]
    assert "(total: 10 lines, 0 remaining)" in reply.text


def test_read_file_negative_offset_reads_the_tail_and_ignores_length(hub, workspace):
    path = workspace / "ten.txt"
    path.write_text(numbered(10))
    reply = hub.call("read_file", path=str(path), offset=-3, length=1)
    assert not reply.is_error
    assert reply.text.startswith("[Reading last 3 lines (total: 10 lines)]\n\n")
    assert body_lines(reply) == ["line 7", "line 8", "line 9"]


def test_length_is_not_checked_for_a_tail_because_it_is_ignored(hub, workspace):
    path = workspace / "ten.txt"
    path.write_text(numbered(10))
    reply = hub.call("read_file", path=str(path), offset=-2, length=0)
    assert not reply.is_error
    assert body_lines(reply) == ["line 8", "line 9"]


def test_a_tail_longer_than_the_file_returns_every_line(hub, workspace):
    path = workspace / "ten.txt"
    path.write_text(numbered(10))
    reply = hub.call("read_file", path=str(path), offset=-50)
    assert reply.text.startswith("[Reading last 10 lines (total: 10 lines)]")
    assert body_lines(reply)[0] == "line 0"


def test_an_offset_past_the_end_says_so_without_failing(hub, workspace):
    path = workspace / "ten.txt"
    path.write_text(numbered(10))
    reply = hub.call("read_file", path=str(path), offset=10)
    assert not reply.is_error
    assert "Offset 10 is past the end of the file, which has 10 lines" in reply.text
    assert "line" not in reply.text.split("]", 1)[1]


def test_an_empty_file_reads_as_zero_lines(hub, workspace):
    path = workspace / "empty.txt"
    path.write_text("")
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error
    assert reply.text == "[Reading 0 lines from start (total: 0 lines, 0 remaining)]"


def test_the_default_length_is_the_fileReadLineLimit_setting(make_hub, real_agent, workspace):
    hub = make_hub(real_agent)
    hub.context.runtime.set("fileReadLineLimit", 4)
    path = workspace / "ten.txt"
    path.write_text(numbered(10))
    reply = hub.call("read_file", path=str(path))
    assert reply.text.startswith("[Reading 4 lines from start (total: 10 lines, 6 remaining)]")
    assert body_lines(reply) == ["line 0", "line 1", "line 2", "line 3"]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"length": 0}, "length must be at least 1"),
        ({"length": -5}, "length must be at least 1"),
        ({"offset": 1.5}, "offset must be a whole number"),
        ({"length": 2.25}, "length must be a whole number"),
    ],
)
def test_bad_offsets_and_lengths_are_refused(hub, workspace, arguments, message):
    path = workspace / "a.txt"
    path.write_text("x\n")
    reply = hub.call("read_file", path=str(path), **arguments)
    assert reply.is_error
    assert message in reply.text


def test_read_file_stops_at_the_response_budget_and_says_where_to_continue(make_hub, real_agent, workspace):
    hub = make_hub(real_agent, response_chars=2000)
    path = workspace / "big.txt"
    path.write_text(numbered(500, width=39))
    first = hub.call("read_file", path=str(path))
    assert not first.is_error
    assert len(first.text) <= 2000
    shown = body_lines(first)
    assert shown[0].strip() == "line 0"
    next_offset = len(shown)
    assert f"(total: 500 lines, {500 - next_offset} remaining)" in first.text
    assert f"Call read_file with offset={next_offset} to continue" in first.text
    second = hub.call("read_file", path=str(path), offset=next_offset)
    assert body_lines(second)[0].strip() == f"line {next_offset}"


def test_the_default_hub_caps_a_large_file_at_100000_characters(hub, workspace):
    path = workspace / "large.txt"
    path.write_text(numbered(3000, width=99))
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error
    assert 99_000 < len(reply.text) <= 100_000
    assert "[Truncated" not in reply.text
    assert "Call read_file with offset=" in reply.text


def test_a_tail_cut_by_the_budget_keeps_the_last_lines(make_hub, real_agent, workspace):
    hub = make_hub(real_agent, response_chars=2000)
    path = workspace / "big.txt"
    path.write_text(numbered(500, width=39))
    reply = hub.call("read_file", path=str(path), offset=-200)
    assert len(reply.text) <= 2000
    shown = body_lines(reply)
    assert shown[-1].strip() == "line 499"
    kept = len(shown)
    assert reply.text.startswith(f"[Reading last {kept} lines (total: 500 lines)]")
    assert f"kept only the last {kept} of the 200 requested lines" in reply.text
    assert f"offset=300, length={200 - kept}" in reply.text


def test_a_line_longer_than_the_budget_is_cut_with_a_note(make_hub, real_agent, workspace):
    hub = make_hub(real_agent, response_chars=1000)
    path = workspace / "long-line.txt"
    path.write_text("x" * 5000 + "\nshort\n")
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error
    assert len(reply.text) <= 1000
    shown = len(body_lines(reply)[0])
    assert f"Line 0 does not fit in this response (limit 1,000 characters); only its first {shown} characters" in (
        reply.text
    )
    assert "read_file cannot page within a line" in reply.text
    assert f"start_process, for example: sed -n '1p' {path} | cut -c{shown + 1}-{2 * shown}" in reply.text
    assert "Call read_file with offset=1 to continue after this line." in reply.text
    tail = hub.call("read_file", path=str(path), offset=-2)
    assert body_lines(tail) == ["short"]
    assert "kept only the last 1 of the 2 requested lines" in tail.text
    assert "offset=0, length=1" in tail.text


def test_the_last_line_of_a_tail_longer_than_the_budget_is_cut_from_the_front(make_hub, real_agent, workspace):
    hub = make_hub(real_agent, response_chars=1000)
    path = workspace / "long-last.txt"
    path.write_text("first\n" + "y" * 4000 + "z\n")
    reply = hub.call("read_file", path=str(path), offset=-1)
    assert len(reply.text) <= 1000
    shown = len(body_lines(reply)[0])
    assert f"Line 1 does not fit in this response (limit 1,000 characters); only its last {shown} characters" in (
        reply.text
    )
    assert "read_file cannot page within a line" in reply.text
    assert f"sed -n '2p' {path} | cut -c1-{shown}" in reply.text
    assert "yz" in reply.text


def test_notes_about_a_long_line_fit_the_budget_even_with_a_long_path(make_hub, real_agent, workspace):
    hub = make_hub(real_agent, response_chars=3000)
    folder = workspace / ("d" * 200)
    folder.mkdir()
    path = folder / ("f" * 200 + ".txt")
    path.write_text("x" * 5000 + "\n")
    for reply in (
        hub.call("read_file", path=str(path)),
        hub.call("read_file", path=str(path), offset=-1),
        hub.call("read_multiple_files", paths=[str(path)]),
    ):
        assert not reply.is_error
        assert len(reply.text) <= 3000
        assert "read_file cannot page within a line" in reply.text
        assert "[Truncated" not in reply.text


def test_a_read_stopped_by_the_devices_size_limit_says_how_to_continue(hub, workspace):
    path = workspace / "huge-second-line.txt"
    path.write_text("short\n" + "x" * (DEVICE_TEXT_LIMIT + 10) + "\nlast\n")
    reply = hub.call("read_file", path=str(path))
    assert not reply.is_error
    assert body_lines(reply) == ["short"]
    assert reply.text.endswith(
        "[Stopped at the device's limit of 4 MiB for one read. Call read_file with offset=1 to continue.]"
    )


def test_a_line_longer_than_the_devices_size_limit_is_named_with_a_way_to_see_it(hub, workspace):
    path = workspace / "huge-second-line.txt"
    path.write_text("short\n" + "x" * (DEVICE_TEXT_LIMIT + 10) + "\nlast\n")
    reply = hub.call("read_file", path=str(path), offset=1)
    assert not reply.is_error
    assert "Line 1 is longer than the device's limit of 4 MiB for one read, so read_file cannot show any of it" in (
        reply.text
    )
    assert f"start_process, for example: sed -n '2p' {path} | cut -c1-" in reply.text
    assert "Call read_file with offset=2 to continue after this line." in reply.text
    assert "xxx" not in reply.text
    after = hub.call("read_file", path=str(path), offset=2)
    assert body_lines(after) == ["last"]


def test_a_binary_file_is_refused_without_its_bytes(hub, workspace):
    path = workspace / "blob.bin"
    path.write_bytes(b"\x00\x01\x02binary\xff" * 10)
    reply = hub.call("read_file", path=str(path))
    assert reply.is_error
    assert "binary" in reply.text
    assert "\x00" not in reply.text


def test_xls_is_refused_for_good_with_a_way_forward(hub, workspace):
    path = workspace / "old.xls"
    path.write_bytes(b"\xd0\xcf\x11\xe0 legacy workbook")
    reply = hub.call("read_file", path=str(path))
    assert reply.is_error
    assert f"read_file does not support .xls files ({path})" in reply.text
    assert XLS_FOR_GOOD in reply.text
    assert "Convert the file to .xlsx" in reply.text


def test_a_path_outside_the_allowed_directories_is_refused(hub, tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("nope\n")
    reply = hub.call("read_file", path=str(outside))
    assert reply.is_error
    assert "outside the allowed directories" in reply.text
    assert "nope" not in reply.text


def test_a_missing_file_is_a_clear_error(hub, workspace):
    reply = hub.call("read_file", path=str(workspace / "nope.txt"))
    assert reply.is_error
    assert 'Device "test"' in reply.text
    assert "no such file" in reply.text


def test_a_directory_is_a_clear_error(hub, workspace):
    reply = hub.call("read_file", path=str(workspace))
    assert reply.is_error
    assert "directory" in reply.text


# --- read_file with isUrl --------------------------------------------------------------------------


ROUTES = {
    "/hello.txt": (200, "text/plain; charset=utf-8", b"hello from the web\nsecond line\n"),
    "/page.html": (200, "text/html", b"<html><body>hi</body></html>"),
    "/blob": (200, "application/octet-stream", b"\x00\x01\x02\x03" * 50),
    "/plain-bytes": (200, "application/octet-stream", b"just text without a type\n"),
    "/big.txt": (200, "text/plain", ("".join(f"web line {i}\n" for i in range(20000))).encode()),
    "/accents.txt": (200, "text/plain; charset=utf-8", ("a" + "é" * 3000).encode()),
    "/missing": (404, "text/plain", b"not here"),
}


@pytest.fixture(scope="module")
def web():
    with serve_routes(ROUTES) as base:
        yield base


def test_read_file_fetches_a_url_on_the_device(hub, web):
    reply = hub.call("read_file", path=f"{web}/hello.txt", isUrl=True, offset=1, length=1)
    assert not reply.is_error
    header = f"[Read {web}/hello.txt on device test: HTTP 200, text/plain; charset=utf-8, 31 bytes]"
    assert reply.text.startswith(header)
    assert reply.text.endswith("hello from the web\nsecond line\n")


def test_html_is_returned_as_text(hub, web):
    reply = hub.call("read_file", path=f"{web}/page.html", isUrl=True)
    assert "<body>hi</body>" in reply.text


def test_an_untyped_body_that_is_text_is_shown(hub, web):
    reply = hub.call("read_file", path=f"{web}/plain-bytes", isUrl=True)
    assert not reply.is_error
    assert "just text without a type" in reply.text


def test_an_http_error_status_is_a_tool_error(hub, web):
    reply = hub.call("read_file", path=f"{web}/missing", isUrl=True)
    assert reply.is_error
    assert "HTTP 404" in reply.text
    assert "not here" in reply.text


def test_a_binary_url_is_refused_without_its_bytes(hub, web):
    reply = hub.call("read_file", path=f"{web}/blob", isUrl=True)
    assert reply.is_error
    assert "binary content" in reply.text
    assert "application/octet-stream" in reply.text


def test_a_large_page_is_cut_at_the_budget_with_a_note(make_hub, real_agent, web):
    hub = make_hub(real_agent, response_chars=3000)
    reply = hub.call("read_file", path=f"{web}/big.txt", isUrl=True)
    assert not reply.is_error
    assert len(reply.text) <= 3000
    assert "web line 0\n" in reply.text
    assert "URLs are read in full and cannot be paged" in reply.text


def test_text_cut_inside_a_character_by_the_fetch_limit_still_reads_as_text(make_hub, real_agent, web):
    hub = make_hub(real_agent, response_chars=1000)
    reply = hub.call("read_file", path=f"{web}/accents.txt", isUrl=True)
    assert not reply.is_error
    assert "aéé" in reply.text
    assert len(reply.text) <= 1000


def test_an_unreachable_url_names_the_url(hub):
    from conftest import closed_port

    url = f"http://127.0.0.1:{closed_port()}/x"
    reply = hub.call("read_file", path=url, isUrl=True)
    assert reply.is_error
    assert f"Could not fetch {url} on device test" in reply.text


# --- read_multiple_files ---------------------------------------------------------------------------


def test_read_multiple_files_reports_a_missing_file_inline(hub, workspace):
    a, b, missing = workspace / "a.txt", workspace / "b.txt", workspace / "missing.txt"
    a.write_text("one\ntwo\n")
    b.write_text("three\n")
    reply = hub.call("read_multiple_files", paths=[str(a), str(missing), str(b)])
    assert not reply.is_error
    text = reply.text
    assert text.startswith("Read 2 of 3 files; 1 failed.")
    assert f"--- {a} ---\n[Reading 2 lines from start (total: 2 lines, 0 remaining)]\none\ntwo" in text
    assert f"--- {b} ---\n[Reading 1 lines from start (total: 1 lines, 0 remaining)]\nthree" in text
    assert f"--- {missing} ---\nError: " in text
    assert text.index(str(a)) < text.index(str(missing)) < text.index(str(b))


def test_read_multiple_files_reports_formats_and_refusals_inline(hub, workspace, tmp_path):
    text_file, sheet, outside = workspace / "t.txt", workspace / "p.xlsx", tmp_path / "o.txt"
    text_file.write_text("fine\n")
    sheet.write_bytes(b"PK\x03\x04")
    outside.write_text("secret\n")
    reply = hub.call("read_multiple_files", paths=[str(text_file), str(sheet), str(outside)])
    assert not reply.is_error
    assert reply.text.startswith("Read 1 of 3 files; 2 failed.")
    assert "outside the allowed directories" in reply.text
    assert "secret" not in reply.text


def test_read_multiple_files_refuses_xls_inline(hub, workspace):
    book, notes = workspace / "old.xls", workspace / "notes.txt"
    book.write_bytes(b"legacy")
    notes.write_text("fine\n")
    reply = hub.call("read_multiple_files", paths=[str(book), str(notes)])
    assert not reply.is_error
    assert reply.text.startswith("Read 1 of 2 files; 1 failed.")
    assert f"Error: read_multiple_files does not support .xls files ({book})" in reply.text
    assert XLS_FOR_GOOD in reply.text


def test_read_multiple_files_explains_files_stopped_by_the_devices_size_limit(hub, workspace):
    huge_first, huge_second = workspace / "huge-first.txt", workspace / "huge-second.txt"
    huge_first.write_text("y" * (DEVICE_TEXT_LIMIT + 1) + "\nafter\n")
    huge_second.write_text("before\n" + "z" * (DEVICE_TEXT_LIMIT + 1) + "\n")
    reply = hub.call("read_multiple_files", paths=[str(huge_first), str(huge_second)])
    assert not reply.is_error
    assert reply.text.startswith("Read 2 of 2 files.")
    assert "Line 0 is longer than the device's limit of 4 MiB for one read" in reply.text
    assert f"sed -n '1p' {huge_first} | cut -c1-" in reply.text
    assert f"Call read_file on {huge_first} with offset=1 to continue after this line." in reply.text
    assert (
        f"before\n[Stopped at the device's limit of 4 MiB for one read. Call read_file on {huge_second} with "
        "offset=1 to continue.]"
    ) in reply.text
    assert "yyy" not in reply.text and "zzz" not in reply.text


def test_read_multiple_files_explains_a_cut_long_line(make_hub, real_agent, workspace):
    hub = make_hub(real_agent, response_chars=2000)
    path = workspace / "long.txt"
    path.write_text("x" * 5000 + "\nnext\n")
    reply = hub.call("read_multiple_files", paths=[str(path)])
    assert not reply.is_error
    assert len(reply.text) <= 2000
    assert "read_file cannot page within a line" in reply.text
    assert f"sed -n '1p' {path} | cut -c" in reply.text
    assert f"Call read_file on {path} with offset=1 to continue after this line." in reply.text


def test_read_multiple_files_shares_the_budget_across_files(make_hub, real_agent, workspace):
    hub = make_hub(real_agent, response_chars=3000)
    paths = []
    for name in ("a", "b", "c"):
        path = workspace / f"{name}.txt"
        path.write_text(numbered(200, width=24))
        paths.append(str(path))
    small = workspace / "small.txt"
    small.write_text("tiny\n")
    reply = hub.call("read_multiple_files", paths=[*paths, str(small)])
    assert not reply.is_error
    assert len(reply.text) <= 3000
    for path in paths:
        assert f"--- {path} ---" in reply.text
        assert f"Call read_file on {path} with offset=" in reply.text
    assert "tiny" in reply.text
    sections = reply.text.split("--- ")[1:4]
    sizes = [len(section) for section in sections]
    assert max(sizes) - min(sizes) < 200


def test_read_multiple_files_uses_the_fileReadLineLimit(make_hub, real_agent, workspace):
    hub = make_hub(real_agent)
    hub.context.runtime.set("fileReadLineLimit", 2)
    path = workspace / "ten.txt"
    path.write_text(numbered(10))
    reply = hub.call("read_multiple_files", paths=[str(path)])
    assert "[Reading 2 lines from start (total: 10 lines, 8 remaining)]\nline 0\nline 1" in reply.text


def test_read_multiple_files_needs_at_least_one_path(hub):
    reply = hub.call("read_multiple_files", paths=[])
    assert reply.is_error
    assert "paths must list at least one file" in reply.text
