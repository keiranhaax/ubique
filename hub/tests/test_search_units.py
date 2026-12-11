"""Unit tests for the pure parts of the search tools: argument mapping, counting and output formats."""

import asyncio
from types import SimpleNamespace

import pytest

from ubique_hub.errors import AgentProtocolError, ToolInputError
from ubique_hub.proc_handles import FILE_NAME, HandleStore, Handles, StoredTally
from ubique_hub.proc_route import Target, restarted
from ubique_hub.search_format import (
    LEGEND,
    Snapshot,
    Tally,
    agent_options,
    count_matches,
    describe,
    fit_results,
    known_tally,
    limit_note,
    render_list,
    render_page,
    render_result,
    render_start,
    render_stop,
    status_of,
    tally_from_page,
)
from ubique_hub.errors import HubError
from ubique_hub.tools.search import current_boot, tally_of


def snapshot(**fields) -> Snapshot:
    base = dict(
        session_id="s1", pattern="needle", search_type="content", path="/w", done=True, error="",
        total=0, limit_reached=False, runtime_ms=12, offset=0, results=(),
    )
    return Snapshot(**(base | fields))


def match(n: int) -> dict:
    return {"file": "/w/a", "line": n, "text": "needle", "kind": "match"}


def context(n: int) -> dict:
    return {"file": "/w/a", "line": n, "text": "near", "kind": "context"}


def test_agent_options_apply_desktop_commander_defaults():
    assert agent_options({"path": "/w", "pattern": "x"}) == {
        "path": "/w", "pattern": "x", "searchType": "files", "ignoreCase": True, "includeHidden": False,
        "contextLines": 5, "literalSearch": False,
    }


def test_agent_options_pass_every_parameter_as_the_agent_types_it():
    options = agent_options({
        "path": "/w", "pattern": "x", "searchType": "content", "filePattern": "*.py", "ignoreCase": False,
        "maxResults": 20.0, "includeHidden": True, "contextLines": 2.0, "earlyTermination": True,
        "literalSearch": True, "timeout_ms": 900,
    })
    assert options == {
        "path": "/w", "pattern": "x", "searchType": "content", "filePattern": "*.py", "ignoreCase": False,
        "maxResults": 20, "includeHidden": True, "contextLines": 2, "earlyTermination": True, "literalSearch": True,
    }
    assert isinstance(options["maxResults"], int) and isinstance(options["contextLines"], int)


def test_agent_options_keep_hidden_files_out_when_a_file_pattern_is_given():
    """ripgrep's --glob lets hidden files through; a final !.* glob keeps them out (later globs win)."""
    assert agent_options({"path": "/w", "pattern": "x", "filePattern": "*.py"})["filePattern"] == "*.py|!.*"
    shown = agent_options({"path": "/w", "pattern": "x", "filePattern": "*.py", "includeHidden": True})
    assert shown["filePattern"] == "*.py"
    assert "filePattern" not in agent_options({"path": "/w", "pattern": "x"})
    assert "filePattern" not in agent_options({"path": "/w", "pattern": "x", "filePattern": "  "})


@pytest.mark.parametrize("name", ["maxResults", "contextLines"])
def test_agent_options_refuse_fractional_counts(name):
    with pytest.raises(ToolInputError, match=f"{name} must be a whole number"):
        agent_options({"path": "/w", "pattern": "x", name: 2.5})


def test_agent_options_drop_values_the_agent_cannot_use():
    options = agent_options({"path": "/w", "pattern": "x", "maxResults": -1, "contextLines": -3})
    assert "maxResults" not in options
    assert options["contextLines"] == 0


def test_render_result_lines():
    assert render_result({"file": "/w/a.py", "kind": "file"}) == "/w/a.py"
    assert render_result({"file": "/w/a.py", "line": 3, "text": "x = 1", "kind": "match"}) == "/w/a.py:3: x = 1"
    assert render_result({"file": "/w/a.py", "line": 4, "text": "y", "kind": "context"}) == "/w/a.py-4- y"


def test_status_of():
    assert status_of(snapshot()) == "COMPLETED"
    assert status_of(snapshot(done=False)) == "IN PROGRESS"
    assert status_of(snapshot(error="search timed out")) == "ERROR (search timed out)"
    assert status_of(snapshot(end_reason="stopped")) == "STOPPED before it finished"
    assert status_of(snapshot(end_reason="completed")) == "COMPLETED"
    assert status_of(snapshot(end_reason="timeout", error="search timed out")) == "ERROR (search timed out)"


def test_fit_results_keeps_whole_lines():
    assert fit_results(["aaa", "bbb", "ccc"], 100) == ["aaa", "bbb", "ccc"]
    assert fit_results(["aaa", "bbb", "ccc"], 8) == ["aaa", "bbb"]
    assert fit_results(["a" * 20], 8) == ["a" * 8]


# --- counting --------------------------------------------------------------------------------------


def test_count_matches_and_tally_from_a_page_that_holds_everything():
    results = (context(1), match(2), context(3))
    assert count_matches(results) == 1
    assert tally_from_page(snapshot(total=3, results=results)) == Tally(matches=1, lines=3)
    assert tally_from_page(snapshot(total=9, results=results)) is None, "lines beyond this page"
    assert tally_from_page(snapshot(total=9, offset=6, results=results)) is None
    assert tally_from_page(snapshot(search_type="files", total=500)) == Tally(500, 500)


def test_known_tally_from_the_store():
    snap = snapshot(total=40)
    assert known_tally(snap, None) is None
    assert known_tally(snap, StoredTally(context=False, matches=None)) == Tally(40, 40)
    assert known_tally(snap, StoredTally(context=True, matches=None)) is None
    assert known_tally(snap, StoredTally(context=True, matches=4)) == Tally(4, 40)


def test_describe():
    assert describe(snapshot(), Tally(1, 7)) == "1 match (7 lines with context)"
    assert describe(snapshot(), Tally(30, 30)) == "30 matches"
    assert describe(snapshot(), Tally(1, 1)) == "1 match"
    assert describe(snapshot(), Tally(0, 0)) == "0 matches"
    assert describe(snapshot(search_type="files"), Tally(2, 2)) == "2 results"


def test_the_store_keeps_search_tallies(tmp_path):
    store = HandleStore(tmp_path / FILE_NAME)
    store.add_search("vps", "s1", "b1", context=True)
    store.add_search("vps", "s2", "b1")
    assert store.search_tally("s1") == StoredTally(context=True, matches=None)
    assert store.search_tally("s2") == StoredTally(context=False, matches=None)
    assert store.search_tally("nope") is None
    store.set_search_matches("s1", 4)
    assert HandleStore(tmp_path / FILE_NAME).search_tally("s1") == StoredTally(context=True, matches=4)
    store.forget_search("s1")
    assert store.search_tally("s1") is None


# --- replies ---------------------------------------------------------------------------------------


def test_render_start_completed_and_in_progress():
    text = render_start("vps", snapshot(total=1, results=(match(1),)), Tally(1, 1), 10_000)
    assert text.splitlines() == [
        'Started content search session: s1 on device "vps"',
        'Pattern: "needle"',
        "Path: /w",
        "Status: COMPLETED, 1 match, 12 ms",
        "Initial results:",
        "/w/a:1: needle",
    ]
    running = render_start("vps", snapshot(done=False), Tally(0, 0), 10_000)
    assert "No results yet." in running
    assert 'The search is still running: call get_more_search_results(sessionId="s1") for more.' in running
    none = render_start("vps", snapshot(), Tally(0, 0), 10_000)
    assert "No matches." in none


def test_render_start_with_context_lines_counts_matches_and_explains_context():
    results = (context(1), match(2), context(3))
    text = render_start("vps", snapshot(total=3, results=results), Tally(1, 3), 10_000)
    assert "Status: COMPLETED, 1 match (3 lines with context), 12 ms" in text
    assert LEGEND in text
    assert "/w/a-1- near" in text


def test_render_start_mentions_more_pages_max_results_and_errors():
    results = tuple(match(i) for i in range(100))
    more = render_start("vps", snapshot(total=150, results=results), Tally(150, 150), 100_000)
    assert '[Showing matches 0-99 of 150. Get more with get_more_search_results(sessionId="s1", offset=100).]' in more
    lines = render_start("vps", snapshot(total=450, results=results), Tally(150, 450), 100_000)
    assert "[Showing lines 0-99 of 450 (matches and context). Get more with" in lines
    text = render_start("vps", snapshot(total=4, limit_reached=True), Tally(4, 4), 10_000)
    assert "[The search stopped at maxResults.]" in text
    error = render_start("vps", snapshot(error="regex parse error"), Tally(0, 0), 10_000)
    assert "Status: ERROR (regex parse error)" in error


def test_render_page_ranges_without_context():
    results = tuple(match(i) for i in range(10, 15))
    page = render_page(snapshot(total=30, offset=10, results=results), Tally(30, 30), 10, 10_000)
    assert page.splitlines()[:2] == [
        'Search s1 (content "needle" in /w): COMPLETED, 30 matches, 12 ms',
        "Matches 10-14 of 30:",
    ]
    assert page.endswith('[15 more matches: get_more_search_results(sessionId="s1", offset=15)]')
    assert LEGEND not in page
    tail = render_page(snapshot(total=30, offset=27, results=results[:3]), Tally(30, 30), -3, 10_000)
    assert "Last 3 matches (27-29 of 30):" in tail
    empty = render_page(snapshot(total=30, offset=30), Tally(30, 30), 40, 10_000)
    assert "No matches in this range (30 matches in total)." in empty
    files = render_page(snapshot(search_type="files", total=3, results=({"file": "/w/x", "kind": "file"},)), Tally(3, 3), 0, 10_000)
    assert "Results 0-0 of 3:" in files
    assert "[2 more results: get_more_search_results" in files


def test_render_page_with_context_names_the_context_lines():
    results = (context(4), match(5), context(6))
    page = render_page(snapshot(total=9, offset=3, results=results), Tally(2, 9), 3, 10_000)
    assert page.splitlines()[:3] == [
        'Search s1 (content "needle" in /w): COMPLETED, 2 matches (9 lines with context), 12 ms',
        "Lines 3-5 of 9 (1 match, 2 context lines):",
        LEGEND,
    ]
    assert page.endswith('[3 more lines (matches and context): get_more_search_results(sessionId="s1", offset=6)]')
    tail = render_page(snapshot(total=9, offset=6, results=results), Tally(2, 9), -3, 10_000)
    assert "Last 3 lines (6-8 of 9; 1 match, 2 context lines):" in tail
    one_more = render_page(snapshot(total=7, offset=3, results=results), Tally(2, 7), 3, 10_000)
    assert one_more.endswith('[1 more line (matches and context): get_more_search_results(sessionId="s1", offset=6)]')


def test_render_page_cut_by_the_budget_names_the_next_offset():
    results = tuple({"file": "/w/" + "x" * 40 + str(i), "kind": "file"} for i in range(50))
    page = render_page(snapshot(search_type="files", total=50, results=results), Tally(50, 50), 0, 1500)
    assert len(page) <= 1500
    shown = page.count("/w/x")
    assert f'get_more_search_results(sessionId="s1", offset={shown})' in page


def test_render_stop_and_list():
    assert render_stop(snapshot(total=7), Tally(1, 7)) == (
        "Search s1 is stopped: 1 match (7 lines with context). Read them with "
        'get_more_search_results(sessionId="s1") until the device cleans the search up (30 minutes after it ends).'
    )
    rows = [(snapshot(total=2), Tally(2, 2)), (snapshot(session_id="s2", done=False, search_type="files"), Tally(0, 0))]
    assert render_list("vps", rows).splitlines() == [
        'Searches on device "vps":',
        's1: content search for "needle" in /w, COMPLETED, 2 matches, 12 ms',
        's2: files search for "needle" in /w, IN PROGRESS, 0 results, 12 ms',
    ]
    assert render_list("vps", []) == 'No searches on device "vps".'


# --- why a search ended, and its limit (agent 0.3.0) ------------------------------------------------

DEFAULT_NOTE = (
    "[The search stopped at the default limit of 500 matches; there may be more. "
    "Run start_search again with maxResults (up to 10,000) for more.]"
)


def test_the_snapshot_reads_the_end_reason_and_the_limit():
    parsed = Snapshot.from_reply(
        "vps", {"sessionId": "s1", "done": True, "endReason": "limit", "maxResults": 500, "maxResultsDefault": True}
    )
    assert (parsed.end_reason, parsed.max_results, parsed.max_results_default) == ("limit", 500, True)
    old = Snapshot.from_reply("vps", {"sessionId": "s1", "done": True, "limitReached": True})
    assert (old.end_reason, old.max_results, old.max_results_default) == ("", 0, False)


def test_limit_note_gives_the_limit_whether_it_was_the_default_and_how_to_get_more():
    assert limit_note(snapshot(limit_reached=True, max_results=500, max_results_default=True)) == DEFAULT_NOTE
    assert limit_note(snapshot(limit_reached=True, max_results=50)) == (
        "[The search stopped at maxResults (50 matches); there may be more. "
        "Run start_search again with a larger maxResults (up to 10,000) for more.]"
    )
    assert limit_note(snapshot(search_type="files", limit_reached=True, max_results=1)) == (
        "[The search stopped at maxResults (1 result); there may be more. "
        "Run start_search again with a larger maxResults (up to 10,000) for more.]"
    )
    assert limit_note(snapshot(limit_reached=True, max_results=10_000)) == (
        "[The search stopped at 10,000 matches, the most one search returns; there may be more. "
        "Narrow the path, pattern or filePattern for the rest.]"
    )
    assert limit_note(snapshot(max_results=500, max_results_default=True)) == "", "the limit was not reached"


def test_every_reply_of_a_search_at_its_limit_says_so():
    snap = snapshot(total=500, results=(match(1),), limit_reached=True, max_results=500, max_results_default=True)
    tally = Tally(500, 500)
    start = render_start("vps", snap, tally, 10_000)
    assert DEFAULT_NOTE in start.splitlines()
    assert "[The search stopped at maxResults.]" not in start
    assert render_page(snap, tally, 0, 10_000).splitlines()[-2:] == [
        '[499 more matches: get_more_search_results(sessionId="s1", offset=1)]',
        DEFAULT_NOTE,
    ]
    assert render_list("vps", [(snap, tally)]).splitlines()[1] == (
        f's1: content search for "needle" in /w, COMPLETED, 500 matches, 12 ms {DEFAULT_NOTE}'
    )
    assert render_stop(snap, tally).splitlines()[-1] == DEFAULT_NOTE


def test_the_limit_note_fits_a_small_budget_next_to_a_cut_result():
    long = {"file": "/w/" + "d" * 60 + "/a.txt", "line": 12, "text": "needle " + "y" * 3000, "kind": "match"}
    snap = snapshot(
        total=500, results=(long, match(13)), limit_reached=True, max_results=500, max_results_default=True
    )
    for render in (
        lambda: render_start("vps", snap, Tally(500, 500), 1200),
        lambda: render_page(snap, Tally(500, 500), 0, 1200),
    ):
        text = render()
        assert len(text) <= 1200, len(text)
        assert DEFAULT_NOTE in text.splitlines()
        assert "get_more_search_results cannot return the rest of a result" in text


def test_a_stopped_search_says_so_and_calls_its_count_partial():
    snap = snapshot(total=7, end_reason="stopped", max_results=500, max_results_default=True)
    tally = Tally(1, 7)
    assert render_stop(snap, tally) == (
        "Search s1 was stopped before it finished; partial count: 1 match (7 lines with context). Read them with "
        'get_more_search_results(sessionId="s1") until the device cleans the search up (30 minutes after it ends).'
    )
    assert render_list("vps", [(snap, tally)]).splitlines()[1] == (
        's1: content search for "needle" in /w, STOPPED before it finished, '
        "partial count: 1 match (7 lines with context), 12 ms"
    )
    assert render_page(snap, tally, 0, 10_000).splitlines()[0] == (
        'Search s1 (content "needle" in /w): STOPPED before it finished, '
        "partial count: 1 match (7 lines with context), 12 ms"
    )


def test_stop_on_a_search_that_had_ended_keeps_its_end():
    done = snapshot(total=2, end_reason="completed", max_results=500, max_results_default=True)
    assert render_stop(done, Tally(2, 2)) == (
        "Search s1 had already ended before stop_search: COMPLETED, 2 matches, 12 ms. Read them with "
        'get_more_search_results(sessionId="s1") until the device cleans the search up (30 minutes after it ends).'
    )
    timed_out = snapshot(end_reason="timeout", error="search timed out", max_results=500)
    assert render_stop(timed_out, Tally(0, 0)).startswith(
        "Search s1 had already ended before stop_search: ERROR (search timed out), 0 matches, 12 ms."
    )


def test_an_agent_without_the_new_fields_gets_todays_replies():
    """An agent before 0.3.0 sends no endReason, maxResults or maxResultsDefault: the hub's replies are
    what they were."""
    reply = {
        "sessionId": "s1", "pattern": "needle", "searchType": "content", "path": "/w", "done": True,
        "totalResults": 4, "limitReached": True, "runtimeMs": 12, "offset": 0, "results": [match(i) for i in range(4)],
    }
    snap = Snapshot.from_reply("vps", reply)
    tally = Tally(4, 4)
    start = render_start("vps", snap, tally, 10_000)
    assert start.splitlines()[3] == "Status: COMPLETED, 4 matches, 12 ms"
    assert start.splitlines()[-1] == "[The search stopped at maxResults.]"
    assert render_page(snap, tally, 0, 10_000).splitlines()[0] == (
        'Search s1 (content "needle" in /w): COMPLETED, 4 matches, 12 ms'
    )
    assert "stopped at" not in render_page(snap, tally, 0, 10_000)
    assert render_list("vps", [(snap, tally)]).splitlines()[1] == (
        's1: content search for "needle" in /w, COMPLETED, 4 matches, 12 ms'
    )
    assert render_stop(snap, tally) == (
        "Search s1 is stopped: 4 matches. Read them with "
        'get_more_search_results(sessionId="s1") until the device cleans the search up (30 minutes after it ends).'
    )


def test_a_search_reply_without_session_id_is_a_protocol_error():
    with pytest.raises(AgentProtocolError, match="missing its sessionId"):
        Snapshot.from_reply("vps", {"done": True})
    parsed = Snapshot.from_reply("vps", {"sessionId": "s9", "totalResults": 2, "results": [{"file": "a", "kind": "file"}]})
    assert (parsed.session_id, parsed.total, parsed.results) == ("s9", 2, ({"file": "a", "kind": "file"},))


# --- the final match count -------------------------------------------------------------------------


class FakeResults:
    """An agent client whose /v1/search/results replies come from a list, one per call."""

    def __init__(self, *replies: dict) -> None:
        self.device = SimpleNamespace(id="vps")
        self.replies = list(replies)
        self.lengths: list[int] = []

    async def search_results(self, budget, **body):
        self.lengths.append(body["length"])
        return self.replies.pop(0)


def reply(total: int, shown: int, done: bool, matches_every: int = 3) -> dict:
    results = [match(i) if i % matches_every == 1 else context(i) for i in range(shown)]
    return {"sessionId": "s1", "searchType": "content", "done": done, "totalResults": total, "results": results}


def test_a_count_from_a_slice_of_a_search_that_just_finished_is_not_kept(tmp_path):
    handles = Handles(HandleStore(tmp_path / FILE_NAME))
    asyncio.run(handles.add_search("vps", "s1", "b1", context=True))
    first_page = Snapshot.from_reply("vps", reply(total=300, shown=100, done=False))
    client = FakeResults(reply(total=450, shown=300, done=True), reply(total=450, shown=450, done=True))
    call = SimpleNamespace(budget=None)

    tally = asyncio.run(tally_of(call, client, handles, first_page))
    assert client.lengths == [300, 450], "the search grew while it was read, so the final range is read again"
    assert tally == Tally(150, 450)
    assert asyncio.run(handles.search_tally("s1")) == StoredTally(context=True, matches=150)


def test_a_running_search_count_is_never_kept(tmp_path):
    handles = Handles(HandleStore(tmp_path / FILE_NAME))
    asyncio.run(handles.add_search("vps", "s1", "b1", context=True))
    first_page = Snapshot.from_reply("vps", reply(total=300, shown=100, done=False))
    client = FakeResults(reply(total=360, shown=300, done=False))
    tally = asyncio.run(tally_of(SimpleNamespace(budget=None), client, handles, first_page))
    assert client.lengths == [300]
    assert tally == Tally(100, 360)
    assert asyncio.run(handles.search_tally("s1")) == StoredTally(context=True, matches=None)


# --- long results and the restart check -----------------------------------------------------------


def test_a_result_longer_than_the_room_is_reported_as_cut_not_skipped():
    long = {"file": "/w/a b.txt", "line": 12, "text": "needle " + "y" * 3000, "kind": "match"}
    results = (long, match(13))
    page = render_page(snapshot(total=2, results=results), Tally(2, 2), 0, 1500)
    assert len(page) <= 1500
    assert "Result 0 (/w/a b.txt line 12) has 3,022 characters; only the first" in page
    assert "get_more_search_results cannot return the rest of a result" in page
    assert "sed -n '12p' '/w/a b.txt' | fold -w 1000" in page
    assert 'get_more_search_results(sessionId="s1", offset=1)' in page
    start = render_start("vps", snapshot(total=2, results=results), Tally(2, 2), 1500)
    assert len(start) <= 1500
    assert "Result 0 (/w/a b.txt line 12) has 3,022 characters" in start


def test_an_unknown_boot_never_counts_as_a_restart():
    status = SimpleNamespace(boot_id="b2")

    async def check(device_id):
        return status

    call = SimpleNamespace(hub=SimpleNamespace(registry=SimpleNamespace(check=check)))
    device = SimpleNamespace(id="vps")
    assert asyncio.run(restarted(call, Target(device, None, "", True))) is False
    assert asyncio.run(restarted(call, Target(device, None, "b1", True))) is True
    assert asyncio.run(restarted(call, Target(device, None, "b2", True))) is False


def test_current_boot_is_empty_when_the_device_does_not_answer():
    async def answers(*, timeout_s):
        return {"bootId": "b7"}

    async def fails(*, timeout_s):
        raise HubError("unreachable")

    assert asyncio.run(current_boot(SimpleNamespace(client=SimpleNamespace(health=answers)))) == "b7"
    assert asyncio.run(current_boot(SimpleNamespace(client=SimpleNamespace(health=fails)))) == ""
