"""Search tools through MCP (the way Claude calls them) against real temporary agents."""

import os
import re

import pytest

from conftest import AgentHandle
from test_processes import recorded, restart  # noqa: F401  (recorded is a fixture)
from ubique_hub.proc_handles import HandleStore

SESSION = re.compile(r"search session: ([0-9a-f]+)")


def session_of(reply) -> str:
    assert not reply.is_error, reply.text
    found = SESSION.search(reply.text)
    assert found, reply.text
    return found.group(1)


@pytest.fixture
def tree(workspace):
    """30 files with one "needle" line each, plus Python files and a hidden file."""
    for i in range(30):
        (workspace / f"note{i:02d}.txt").write_text(f"before {i}\nneedle number {i}\nafter {i}\n")
    (workspace / "src").mkdir()
    (workspace / "src" / "app.py").write_text("def run():\n    return Foo(bar)\n")
    (workspace / "src" / "util.py").write_text("FOO = 1\n")
    (workspace / "README.md").write_text("Find me\n")
    (workspace / ".hidden.py").write_text("needle hidden\n")
    return workspace


def test_content_search_pages_results_and_stops(hub, tree):
    reply = hub.call("start_search", path=str(tree), pattern="needle", searchType="content", contextLines=0)
    sid = session_of(reply)
    assert reply.text.startswith(f'Started content search session: {sid} on device "test"')
    assert 'Pattern: "needle"' in reply.text
    assert "Status: COMPLETED, 30 matches," in reply.text
    assert re.search(r"note\d\d\.txt:2: needle number \d+", reply.text)
    assert ".hidden.py" not in reply.text

    page = hub.call("get_more_search_results", sessionId=sid, offset=10, length=5)
    assert not page.is_error, page.text
    assert "Matches 10-14 of 30:" in page.text
    assert len(re.findall(r":2: needle number", page.text)) == 5
    assert f'get_more_search_results(sessionId="{sid}", offset=15)' in page.text

    tail = hub.call("get_more_search_results", sessionId=sid, offset=-3)
    assert "Last 3 matches (27-29 of 30):" in tail.text
    assert len(re.findall(r":2: needle number", tail.text)) == 3

    stopped = hub.call("stop_search", sessionId=sid)
    assert not stopped.is_error, stopped.text
    assert stopped.text.startswith(f"Search {sid} had already ended before stop_search: COMPLETED, 30 matches,")

    listed = hub.call("list_searches")
    assert not listed.is_error, listed.text
    assert f'{sid}: content search for "needle" in {tree}' in listed.text


def test_content_search_shows_context_lines_by_default(hub, tree):
    reply = hub.call("start_search", path=str(tree / "note05.txt"), pattern="needle", searchType="content")
    session_of(reply)
    assert "note05.txt-1- before 5" in reply.text
    assert "note05.txt:2: needle number 5" in reply.text
    assert "note05.txt-3- after 5" in reply.text


def test_file_name_search_is_the_default_and_takes_globs(hub, tree):
    reply = hub.call("start_search", path=str(tree), pattern="*.py")
    sid = session_of(reply)
    assert reply.text.startswith(f"Started files search session: {sid}")
    assert "Status: COMPLETED, 2 results" in reply.text
    assert str(tree / "src" / "app.py") in reply.text
    assert str(tree / "src" / "util.py") in reply.text
    hidden = hub.call("start_search", path=str(tree), pattern="*.py", includeHidden=True)
    assert "3 results" in hidden.text
    assert ".hidden.py" in hidden.text


def test_file_name_search_ignores_case_unless_told_not_to(hub, tree):
    assert "1 result" in hub.call("start_search", path=str(tree), pattern="readme.md").text
    exact = hub.call("start_search", path=str(tree), pattern="readme.md", ignoreCase=False)
    assert "Status: COMPLETED, 0 results" in exact.text
    assert "No matches." in exact.text


def test_literal_search_and_case_sensitivity(hub, tree):
    literal = hub.call(
        "start_search", path=str(tree), pattern="Foo(bar)", searchType="content", literalSearch=True, contextLines=0
    )
    assert "app.py:2:     return Foo(bar)" in literal.text
    sensitive = hub.call(
        "start_search", path=str(tree / "src"), pattern="foo", searchType="content", ignoreCase=False, contextLines=0
    )
    assert "0 matches" in sensitive.text
    insensitive = hub.call("start_search", path=str(tree / "src"), pattern="foo", searchType="content", contextLines=0)
    assert "2 matches" in insensitive.text


def test_file_pattern_and_max_results(hub, tree):
    only_py = hub.call(
        "start_search", path=str(tree), pattern="needle|bar", searchType="content", filePattern="*.py", contextLines=0
    )
    assert "app.py:2:" in only_py.text
    assert "note" not in only_py.text, "the .txt files are filtered out"
    assert ".hidden.py" not in only_py.text, "includeHidden is false, so the hidden fixture stays out"
    capped = hub.call("start_search", path=str(tree), pattern="needle", searchType="content", maxResults=4, contextLines=0)
    assert "Status: COMPLETED, 4 matches," in capped.text
    note = (
        "[The search stopped at maxResults (4 matches); there may be more. "
        "Run start_search again with a larger maxResults (up to 10,000) for more.]"
    )
    assert note in capped.text.splitlines()
    sid = session_of(capped)
    assert note in hub.call("get_more_search_results", sessionId=sid, offset=2).text.splitlines()
    assert listed_line(hub, sid).endswith(note)


def test_a_file_pattern_never_brings_back_hidden_files_unless_asked(hub, workspace):
    for relative in ("src/app.py", ".hidden.py", ".cache/inner.py", ".conf/settings.py", ".conf/.secret.py"):
        path = workspace / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("needle\n")
    content = dict(searchType="content", contextLines=0, filePattern="*.py")
    plain = hub.call("start_search", path=str(workspace), pattern="needle", **content)
    assert "Status: COMPLETED, 1 match," in plain.text
    assert "src/app.py:1: needle" in plain.text
    shown = hub.call("start_search", path=str(workspace), pattern="needle", includeHidden=True, **content)
    assert "Status: COMPLETED, 5 matches," in shown.text
    names = hub.call("start_search", path=str(workspace), pattern="*.py", filePattern="*.py")
    assert "Status: COMPLETED, 1 result," in names.text
    inside = hub.call("start_search", path=str(workspace / ".conf"), pattern="needle", **content)
    assert "Status: COMPLETED, 1 match," in inside.text, "a hidden root is searched; hidden entries below it are not"
    assert "settings.py:1: needle" in inside.text


@pytest.mark.parametrize(
    "tool, arguments, name",
    [
        ("start_search", {"maxResults": 2.5}, "maxResults"),
        ("start_search", {"contextLines": 1.5}, "contextLines"),
        ("get_more_search_results", {"length": 2.5}, "length"),
        ("get_more_search_results", {"offset": 0.5}, "offset"),
    ],
)
def test_counts_offsets_and_lengths_must_be_whole(hub, tree, tool, arguments, name):
    if tool == "start_search":
        reply = hub.call(tool, path=str(tree), pattern="needle", searchType="content", **arguments)
    else:
        sid = session_of(hub.call("start_search", path=str(tree), pattern="*.py"))
        reply = hub.call(tool, sessionId=sid, **arguments)
    assert reply.is_error
    assert f"{name} must be a whole number" in reply.text


def test_a_result_longer_than_the_budget_says_its_rest_cannot_be_paged(make_hub, real_agent, workspace):
    small = make_hub(real_agent, response_chars=1500)
    (workspace / "long.txt").write_text("needle " + "y" * 900 + "\nneedle short\n")
    sid = session_of(small.call("start_search", path=str(workspace), pattern="needle", searchType="content", contextLines=0))
    page = small.call("get_more_search_results", sessionId=sid)
    assert len(page.text) <= 1500
    assert f"Result 0 ({workspace / 'long.txt'} line 1) has" in page.text
    assert "get_more_search_results cannot return the rest of a result" in page.text
    assert f'get_more_search_results(sessionId="{sid}", offset=1)' in page.text


def test_more_results_than_one_page_point_to_get_more_search_results(hub, tree):
    for i in range(120):
        (tree / f"extra{i:03d}.txt").write_text("needle\n")
    reply = hub.call("start_search", path=str(tree), pattern="needle", searchType="content", contextLines=0)
    sid = session_of(reply)
    assert "150 matches" in reply.text
    assert "Showing matches 0-99 of 150." in reply.text
    assert f'get_more_search_results(sessionId="{sid}", offset=100)' in reply.text


def test_a_page_larger_than_the_response_budget_is_cut_with_the_next_offset(make_hub, real_agent, workspace):
    small = make_hub(real_agent, response_chars=3000)
    for i in range(60):
        (workspace / f"long-file-name-number-{i:03d}.txt").write_text("x")
    sid = session_of(small.call("start_search", path=str(workspace), pattern="*.txt"))
    page = small.call("get_more_search_results", sessionId=sid, offset=0, length=60)
    assert len(page.text) <= 3000
    found = re.search(r'get_more_search_results\(sessionId="[0-9a-f]+", offset=(\d+)\)', page.text)
    assert found, page.text[-300:]
    shown = page.text.count("long-file-name-number-")
    assert int(found.group(1)) == shown


def listed_line(hub, sid: str) -> str:
    listed = hub.call("list_searches")
    assert not listed.is_error, listed.text
    return next(line for line in listed.text.splitlines() if line.startswith(f"{sid}:"))


DEFAULT_LIMIT_NOTE = (
    "[The search stopped at the default limit of 500 matches; there may be more. "
    "Run start_search again with maxResults (up to 10,000) for more.]"
)


def test_a_search_at_the_default_limit_says_so_in_every_reply(hub, workspace):
    (workspace / "many.txt").write_text("needle\n" * 600)
    reply = hub.call("start_search", path=str(workspace), pattern="needle", searchType="content", contextLines=0)
    sid = session_of(reply)
    assert "Status: COMPLETED, 500 matches," in reply.text
    assert DEFAULT_LIMIT_NOTE in reply.text.splitlines()
    page = hub.call("get_more_search_results", sessionId=sid, offset=495)
    assert "Matches 495-499 of 500:" in page.text
    assert page.text.splitlines()[-1] == DEFAULT_LIMIT_NOTE
    line = listed_line(hub, sid)
    assert line.startswith(f'{sid}: content search for "needle" in {workspace}, COMPLETED, 500 matches, ')
    assert line.endswith(f" ms {DEFAULT_LIMIT_NOTE}")
    assert hub.call("stop_search", sessionId=sid).text.splitlines()[-1] == DEFAULT_LIMIT_NOTE


def test_a_file_search_at_its_limit_counts_results(hub, tree):
    reply = hub.call("start_search", path=str(tree), pattern="*.txt", maxResults=2)
    session_of(reply)
    assert "Status: COMPLETED, 2 results," in reply.text
    assert (
        "[The search stopped at maxResults (2 results); there may be more. "
        "Run start_search again with a larger maxResults (up to 10,000) for more.]"
    ) in reply.text.splitlines()


def test_a_search_stopped_before_it_finished_says_so_everywhere(hub, workspace):
    """ripgrep blocks reading a named pipe, so this search runs until stop_search ends it."""
    pipe = workspace / "pipe"
    os.mkfifo(pipe)
    reply = hub.call(
        "start_search", path=str(pipe), pattern="needle", searchType="content", contextLines=0, timeout_ms=100
    )
    sid = session_of(reply)
    assert "Status: IN PROGRESS, 0 matches," in reply.text

    stopped = hub.call("stop_search", sessionId=sid)
    assert not stopped.is_error, stopped.text
    assert stopped.text.startswith(f"Search {sid} was stopped before it finished; partial count: 0 matches.")
    state = "STOPPED before it finished, partial count: 0 matches,"
    page = hub.call("get_more_search_results", sessionId=sid)
    assert not page.is_error, page.text
    assert page.text.splitlines()[0].startswith(f'Search {sid} (content "needle" in {pipe}): {state}')
    line = listed_line(hub, sid)
    assert line.startswith(f'{sid}: content search for "needle" in {pipe}, {state}')
    assert "COMPLETED" not in page.text + line


def test_a_search_that_cannot_start_is_an_error_and_leaves_no_session(make_hub, start_agent):
    agent: AgentHandle = start_agent("search-refused")
    hub = make_hub(agent)
    missing = agent.workspace / "nope"
    for search_type in ("files", "content"):
        reply = hub.call("start_search", path=str(missing), pattern="x", searchType=search_type)
        assert reply.is_error, reply.text
        assert reply.text == hub.call("get_file_info", path=str(missing)).text, "the file tools' form"
        assert str(missing) in reply.text
    (agent.workspace / "a.txt").write_text("x\n")
    regex = hub.call("start_search", path=str(agent.workspace), pattern="(", searchType="content")
    assert regex.is_error, regex.text
    assert regex.text.startswith('Device "search-refused": ripgrep refused the search: rg: regex parse error:')
    glob = hub.call("start_search", path=str(agent.workspace), pattern="a", filePattern="[")
    assert glob.is_error, glob.text
    assert "ripgrep refused the search: rg: error parsing glob '['" in glob.text
    assert hub.call("list_searches").text == 'No searches on device "search-refused".'


def test_unknown_search_session_is_a_clear_error(hub):
    reply = hub.call("get_more_search_results", sessionId="0123456789abcdef")
    assert reply.is_error
    assert "no such search session" in reply.text


def test_a_search_outside_the_allowed_directories_is_refused(hub):
    reply = hub.call("start_search", path="/etc", pattern="passwd")
    assert reply.is_error
    assert "denied" in reply.text


def test_fractional_offsets_are_refused(hub, tree):
    sid = session_of(hub.call("start_search", path=str(tree), pattern="*.py"))
    reply = hub.call("get_more_search_results", sessionId=sid, offset=1.5)
    assert reply.is_error
    assert "offset must be a whole number" in reply.text


def test_search_handles_survive_a_hub_restart(make_hub, real_agent, start_agent, tmp_path, tree):
    other = start_agent("search-other")
    state = tmp_path / "hub-state"
    first = make_hub(real_agent, other, state_dir=str(state))
    sid = session_of(first.call("start_search", path=str(tree), pattern="*.txt", deviceId="test"))
    first.stop()
    second = make_hub(real_agent, other, state_dir=str(state))
    page = second.call("get_more_search_results", sessionId=sid, length=2)
    assert not page.is_error, page.text
    assert "Results 0-1 of 30:" in page.text
    assert not second.call("stop_search", sessionId=sid).is_error


def test_an_agent_restart_ends_the_search_with_a_clear_message(make_hub, start_agent):
    agent: AgentHandle = start_agent("search-restarts")
    (agent.workspace / "a.txt").write_text("needle\n")
    hub = make_hub(agent)
    sid = session_of(hub.call("start_search", path=str(agent.workspace), pattern="*.txt"))
    restart(agent)
    reply = hub.call("get_more_search_results", sessionId=sid)
    assert reply.is_error
    assert f'Search {sid} on device "search-restarts" ended because the agent restarted' in reply.text
    assert HandleStore.in_dir(hub.settings.state_dir).search(sid) is None


def test_start_search_records_the_agent_boot_current_at_the_start(make_hub, start_agent):
    from test_processes import agent_boot

    agent: AgentHandle = start_agent("search-boot")
    (agent.workspace / "a.txt").write_text("needle\n")
    hub = make_hub(agent)
    restart(agent)  # the hub's registry still holds the boot ID of its last poll
    sid = session_of(hub.call("start_search", path=str(agent.workspace), pattern="*.txt"))
    assert HandleStore.in_dir(hub.settings.state_dir).search(sid).boot_id == agent_boot(agent)


def test_list_searches_without_searches(make_hub, start_agent):
    hub = make_hub(start_agent("no-searches"))
    reply = hub.call("list_searches")
    assert not reply.is_error
    assert reply.text == 'No searches on device "no-searches".'


def test_list_searches_drops_handles_the_agent_no_longer_has(make_hub, start_agent):
    agent: AgentHandle = start_agent("search-list-restarts")
    hub = make_hub(agent)
    sid = session_of(hub.call("start_search", path=str(agent.workspace), pattern="*"))
    store = HandleStore.in_dir(hub.settings.state_dir)
    assert store.search(sid) is not None
    restart(agent)
    reply = hub.call("list_searches")
    assert not reply.is_error, reply.text
    assert sid not in reply.text
    assert store.search(sid) is None


def test_search_calls_routed_by_the_handle_map_are_audited_with_their_device(recorded, make_hub, real_agent, start_agent, tree):
    two = make_hub(real_agent, start_agent("search-audit-other"))
    sid = session_of(two.call("start_search", path=str(tree), pattern="*.txt", deviceId="test"))
    for tool in ("get_more_search_results", "stop_search"):
        reply = two.call(tool, sessionId=sid)
        assert not reply.is_error, (tool, reply.text)
        assert recorded.devices(tool) == ["test"], tool


# --- matches and context lines are counted apart -------------------------------------------------


def one_match_file(directory):
    path = directory / "one.txt"
    path.write_text("".join(f"line {i}\n" for i in range(1, 21)).replace("line 10\n", "the needle\n"))
    return path


def test_one_match_with_context_is_reported_as_one_match_everywhere(hub, workspace):
    one_match_file(workspace)
    reply = hub.call("start_search", path=str(workspace), pattern="needle", searchType="content")
    sid = session_of(reply)
    counted = "1 match (11 lines with context)"
    assert f"Status: COMPLETED, {counted}," in reply.text
    assert "11 results" not in reply.text
    assert "one.txt:10: the needle" in reply.text
    assert "Context lines around a match are shown as path-line- text; matches as path:line: text." in reply.text

    page = hub.call("get_more_search_results", sessionId=sid)
    assert not page.is_error, page.text
    assert counted in page.text.splitlines()[0]
    assert "Lines 0-10 of 11 (1 match, 10 context lines):" in page.text
    assert "Context lines around a match are shown as path-line- text" in page.text
    assert "one.txt-5- line 5" in page.text and "one.txt-15- line 15" in page.text
    assert "11 results" not in page.text

    later = hub.call("get_more_search_results", sessionId=sid, offset=6)
    assert "Lines 6-10 of 11 (0 matches, 5 context lines):" in later.text
    assert counted in later.text

    stopped = hub.call("stop_search", sessionId=sid)
    assert f"had already ended before stop_search: COMPLETED, {counted}," in stopped.text
    listed = hub.call("list_searches")
    line = next(l for l in listed.text.splitlines() if l.startswith(sid))
    assert counted in line


def test_matches_are_counted_beyond_the_first_page(hub, workspace):
    for i in range(150):
        (workspace / f"f{i:03d}.txt").write_text(f"before\nneedle {i}\nafter\n")
    reply = hub.call("start_search", path=str(workspace), pattern="needle", searchType="content", contextLines=1)
    sid = session_of(reply)
    counted = "150 matches (450 lines with context)"
    assert f"Status: COMPLETED, {counted}," in reply.text
    assert "Showing lines 0-99 of 450 (matches and context)." in reply.text
    assert f'get_more_search_results(sessionId="{sid}", offset=100)' in reply.text

    page = hub.call("get_more_search_results", sessionId=sid, offset=440)
    assert counted in page.text.splitlines()[0]
    assert re.search(r"Lines 440-449 of 450 \(\d+ matches?, \d+ context lines\):", page.text)
    tail = hub.call("get_more_search_results", sessionId=sid, offset=-3)
    assert "Last 3 lines (447-449 of 450; 1 match, 2 context lines):" in tail.text


def test_a_file_search_still_counts_results(hub, tree):
    reply = hub.call("start_search", path=str(tree), pattern="*.py")
    assert "Status: COMPLETED, 2 results," in reply.text
    assert "Context lines" not in reply.text
