"""Unit tests for the pure parts of the process tools: the handle map and the output formats."""

import asyncio
import threading
from types import SimpleNamespace

import pytest

from ubique_hub.errors import AgentProtocolError, ToolInputError
from ubique_hub.proc_format import (
    ProcResult,
    Timing,
    clean_repl_output,
    ended_handles,
    fit_lines,
    format_duration,
    render_exited_input,
    render_interact,
    render_kill,
    render_processes,
    render_read,
    render_sessions,
    render_start,
    render_terminate,
    split_prompt,
)
from ubique_hub.proc_handles import (
    ENDED_TTL_S,
    FILE_NAME,
    PROGRAM_PLACEHOLDER,
    HandleStore,
    Handles,
    ProcessHandle,
    program_label,
)
from ubique_hub.proc_route import Target, whole_number
from ubique_hub.tools.processes import busy_after_input


def result(**fields) -> ProcResult:
    base = dict(
        pid=42, boot_id="b1", state="exited", exit_code=0, output="", start_line=0, lines_read=0,
        total_lines=0, remaining=0, runtime_ms=1500,
    )
    return ProcResult(**(base | fields))


# --- the handle map ------------------------------------------------------------------------------


def test_the_store_keeps_process_handles_across_instances(tmp_path):
    HandleStore.in_dir(tmp_path).add_process("vps", 42, "b1", "python3 -i")
    again = HandleStore.in_dir(tmp_path)
    assert again.processes(42) == [ProcessHandle("vps", 42, "b1", "python3")]
    assert again.processes(43) == []
    assert (tmp_path / FILE_NAME).stat().st_mode & 0o077 == 0


def test_a_new_boot_keeps_the_handles_of_earlier_boots_on_that_device_as_ended(tmp_path):
    clock = [1000.0]
    store = HandleStore(tmp_path / FILE_NAME, clock=lambda: clock[0])
    store.add_process("vps", 1, "old", "a")
    store.add_process("mac1", 1, "old", "b")
    clock[0] = 1010.0
    store.add_process("vps", 2, "new", "c")
    by_device = {h.device_id: h for h in store.processes(1)}
    assert by_device == {
        "vps": ProcessHandle("vps", 1, "old", "a", ended=1010.0),
        "mac1": ProcessHandle("mac1", 1, "old", "b"),
    }
    assert store.device_processes("vps") == [ProcessHandle("vps", 1, "old", "a", ended=1010.0), ProcessHandle("vps", 2, "new", "c")]


def test_ended_handles_are_kept_for_a_day_and_live_ones_stay(tmp_path):
    clock = [0.0]
    store = HandleStore(tmp_path / FILE_NAME, clock=lambda: clock[0])
    store.add_process("vps", 1, "b1", "sleep 1")
    store.mark_ended("vps", [1])
    clock[0] = 5.0
    store.mark_ended("vps", [1])
    assert store.processes(1)[0].ended == 0.0, "the first end time stays"
    clock[0] = ENDED_TTL_S - 1
    store.add_process("vps", 2, "b1", "x")
    assert [h.pid for h in store.device_processes("vps")] == [1, 2]
    clock[0] = ENDED_TTL_S + 1
    store.add_process("vps", 3, "b1", "x")
    assert [h.pid for h in store.device_processes("vps")] == [2, 3]


def test_a_new_session_on_an_ended_pid_replaces_its_handle(tmp_path):
    store = HandleStore.in_dir(tmp_path)
    store.add_process("vps", 1, "b1", "sleep 1")
    store.mark_ended("vps", [1])
    store.add_process("vps", 1, "b2", "python3 -i")
    assert store.processes(1) == [ProcessHandle("vps", 1, "b2", "python3")]


def test_the_store_keeps_the_output_line_of_a_quiet_input(tmp_path):
    store = HandleStore.in_dir(tmp_path)
    store.add_process("vps", 4, "b1", "python3 -i")
    store.set_input_line("vps", 4, 7)
    assert store.processes(4)[0].input_line == 7
    store.set_input_line("vps", 4, None)
    assert store.processes(4)[0].input_line is None


def test_the_store_reopens_after_close(tmp_path):
    store = HandleStore.in_dir(tmp_path)
    store.add_process("vps", 3, "b1", "sleep 1")
    store.close()
    store.close()
    assert [h.pid for h in store.processes(3)] == [3]


def test_busy_after_input_reports_running_until_output_arrives(tmp_path):
    handles = Handles(HandleStore(tmp_path / FILE_NAME))

    def busy(res, offset, mark=3):
        asyncio.run(handles.set_input_line("vps", 42, mark))
        target = Target(SimpleNamespace(id="vps"), None, "b1", True, mark)
        return asyncio.run(busy_after_input(handles, target, 42, res, offset))

    def mark():
        return asyncio.run(handles.processes(42))[0].input_line

    asyncio.run(handles.add_process("vps", 42, "b1", "python3 -i"))
    stale = result(state="waiting_for_input", exit_code=None, output="", total_lines=3)
    assert busy(stale, 0).state == "running"
    assert busy(stale, -1).state == "running", "an absolute read with no new line cannot see new output"
    assert mark() == 3
    assert busy(result(total_lines=3), 0).state == "exited"

    prompt_again = result(state="waiting_for_input", exit_code=None, output=">>> ", total_lines=3)
    assert busy(prompt_again, 0).state == "waiting_for_input", "new output after the input: trust the prompt"
    assert mark() is None
    more_lines = result(state="waiting_for_input", exit_code=None, output="", total_lines=5)
    assert busy(more_lines, 1).state == "waiting_for_input"
    assert mark() is None

    unmarked = Target(SimpleNamespace(id="vps"), None, "b1", True, None)
    assert asyncio.run(busy_after_input(handles, unmarked, 42, stale, 0)) is stale


def test_the_same_pid_on_two_devices_gives_two_handles(tmp_path):
    store = HandleStore.in_dir(tmp_path)
    store.add_process("vps", 7, "b", "a")
    store.add_process("mac1", 7, "m", "b")
    assert sorted(h.device_id for h in store.processes(7)) == ["mac1", "vps"]
    store.mark_ended("vps", [7])
    assert {h.device_id: h.ended is not None for h in store.processes(7)} == {"vps": True, "mac1": False}


def test_handles_run_every_store_operation_on_one_worker_thread(tmp_path, monkeypatch):
    seen: list[str] = []
    original = HandleStore.processes

    def spy(self, pid):
        seen.append(threading.current_thread().name)
        return original(self, pid)

    monkeypatch.setattr(HandleStore, "processes", spy)
    handles = Handles.for_state_dir(tmp_path)
    assert Handles.for_state_dir(tmp_path).store is handles.store, "one store (one connection) per state dir"

    async def calls():
        return await asyncio.gather(*(handles.processes(i) for i in range(5)))

    assert asyncio.run(calls()) == [[]] * 5
    assert len(set(seen)) == 1
    assert seen[0].startswith("ubique-handles") and seen[0] != threading.current_thread().name


def test_search_handles(tmp_path):
    clock = [1000.0]
    store = HandleStore(tmp_path / FILE_NAME, clock=lambda: clock[0])
    store.add_search("vps", "s1", "b1")
    assert store.search("s1").device_id == "vps"
    assert store.search("nope") is None
    clock[0] += 3 * 3600
    store.add_search("vps", "s2", "b1")
    assert store.search("s1") is None, "old search handles are pruned"
    assert [h.session_id for h in store.device_searches("vps")] == ["s2"]
    store.forget_search("s2")
    assert store.search("s2") is None


# --- arguments -----------------------------------------------------------------------------------


@pytest.mark.parametrize("value, expected", [(3, 3), (3.0, 3), (-2, -2), (0, 0)])
def test_whole_number_accepts_integers(value, expected):
    assert whole_number("offset", value) == expected


@pytest.mark.parametrize("value", [2.5, float("inf"), True])
def test_whole_number_refuses_other_values(value):
    with pytest.raises(ToolInputError, match="offset must be a whole number"):
        whole_number("offset", value)


# --- formats -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ms, text", [(0, "0.0 s"), (1500, "1.5 s"), (59_949, "59.9 s"), (61_000, "1 min 1 s"), (3_720_000, "1 h 2 min")]
)
def test_format_duration(ms, text):
    assert format_duration(ms) == text


def test_split_prompt_only_when_waiting_and_the_last_line_is_unfinished():
    assert split_prompt("43\n>>> ", "waiting_for_input") == ("43\n", ">>> ")
    assert split_prompt("43\n>>> ", "running") == ("43\n>>> ", None)
    assert split_prompt("43\n", "waiting_for_input") == ("43\n", None)


def test_clean_repl_output_removes_python_prompts_only_for_python():
    assert clean_repl_output("... ... 0\n1\n", ">>> ") == "0\n1\n"
    assert clean_repl_output("... loading\n", "$ ") == "... loading\n"
    assert clean_repl_output("x\n", None) == "x\n"


def test_fit_lines_cuts_at_a_line_break():
    assert fit_lines("a\nb\nc\n", 100) == ("a\nb\nc\n", None)
    assert fit_lines("aaa\nbbb\nccc\n", 9) == ("aaa\nbbb\n", 2)
    assert fit_lines("x" * 50 + "\nshort\n", 10) == ("x" * 10, 0)


def test_render_start_for_each_state():
    done = render_start("vps", result(output="hi\n"), None, 10_000)
    assert done == 'Process started with PID 42 on device "vps".\nInitial output:\nhi\n[Process 42 finished with exit code 0 after 1.5 s.]'
    waiting = render_start("vps", result(state="waiting_for_input", exit_code=None, output="Py\n>>> "), None, 10_000)
    assert 'Py\n[Process 42 is waiting for input (prompt ">>>"). Send input with interact_with_process.]' in waiting
    running = render_start("vps", result(state="running", exit_code=None), None, 10_000)
    assert "Initial output:\n(no output yet)\n[Process 42 is still running (1.5 s so far)." in running


def test_render_start_mentions_lines_still_waiting():
    text = render_start("vps", result(output="1\n", remaining=5), None, 10_000)
    assert "[5 more lines are waiting: read them with read_process_output(pid=42).]" in text


def test_render_start_with_timing():
    text = render_start("vps", result(state="running", exit_code=None), Timing(call_ms=3100, wait_ms=3000), 10_000)
    assert "Timing: exit reason: timeout; call 3100 ms; wait limit: 3000 ms; process runtime 1500 ms" in text


def test_render_interact_treats_an_old_prompt_without_new_output_as_still_running():
    text = render_interact(result(state="waiting_for_input", exit_code=None, output=""), None, 10_000)
    assert text.startswith("(no output)\n[Process 42 is still running")


def test_render_interact_cleans_the_prompt():
    text = render_interact(result(state="waiting_for_input", exit_code=None, output="43\n>>> "), None, 10_000)
    assert text == '43\n[Process 42 is waiting for input (prompt ">>>"). Send input with interact_with_process.]'


def test_render_read_headers():
    page = result(output="a\nb\n", start_line=5, lines_read=2, total_lines=30, remaining=23)
    assert render_read(page, 5, None, 10_000).startswith(
        "[Reading 2 lines from line 5 (total: 30 lines, 23 remaining)]\na\nb\n[23 more lines after these: "
        "call read_process_output(pid=42, offset=7).]"
    )
    new = result(output="a\n", start_line=3, lines_read=1, total_lines=4, remaining=0)
    assert render_read(new, 0, None, 10_000).startswith("[Reading 1 new lines from line 3 (total: 4 lines, 0 remaining)]")
    tail = result(output="z\n", start_line=29, lines_read=1, total_lines=30, remaining=0)
    assert render_read(tail, -1, None, 10_000).startswith("[Reading last 1 lines from line 29 (total: 30 lines")
    empty = result(total_lines=30)
    assert render_read(empty, 0, None, 10_000).startswith("[No new output (total: 30 lines)]\n[Process 42 finished")


def test_a_first_line_longer_than_the_room_is_reported_as_cut_not_skipped():
    page = result(output="x" * 500 + "\nafter\n", start_line=4, lines_read=2, total_lines=6, remaining=0)
    text = render_read(page, 4, None, 100)
    assert "x" * 100 in text and "x" * 101 not in text
    assert "[Line 4 has 500 characters; only the first 100 fit in this response" in text
    assert "read_process_output cannot return the rest of a line" in text
    assert "read_process_output(pid=42, offset=5)" in text
    assert "for the rest" not in text
    last = render_read(result(output="y" * 500, start_line=9, lines_read=1, total_lines=10), 9, None, 100)
    assert "[Line 9 has 500 characters" in last
    assert "offset=10" not in last, "no line follows the last one"


def test_render_read_cuts_with_an_absolute_offset():
    page = result(output="".join(f"line{i}\n" for i in range(100)), start_line=10, lines_read=100, total_lines=110)
    text = render_read(page, 0, None, 200)
    assert "call read_process_output(pid=42, offset=" in text
    kept = text.count("\nline")
    assert f"offset={10 + kept})" in text


def test_render_terminate():
    assert render_terminate(result(exit_code=143)) == "Process 42 terminated (exit code 143)."
    still = render_terminate(result(state="running", exit_code=None))
    assert "still running" in still


def test_a_reply_from_an_agent_without_the_new_fields_reads_as_before():
    """Agents before 0.3.0 send neither alreadyExited nor droppedFrom: replies stay as they were."""
    reply = {"pid": 42, "state": "exited", "exitCode": 0, "bootId": "b", "output": "a\nb", "startLine": 5,
             "linesRead": 2, "totalLines": 30, "remaining": 23, "runtimeMs": 1500}
    parsed = ProcResult.from_reply("vps", reply)
    assert (parsed.already_exited, parsed.dropped_from) == (False, None)
    assert render_terminate(parsed) == "Process 42 terminated (exit code 0)."
    assert render_read(parsed, 5, None, 10_000) == (
        "[Reading 2 lines from line 5 (total: 30 lines, 23 remaining)]\na\nb\n"
        "[23 more lines after these: call read_process_output(pid=42, offset=7).]\n"
        "[Process 42 finished with exit code 0 after 1.5 s.]"
    )


def test_the_new_fields_are_read_from_the_reply():
    reply = {"pid": 3, "state": "exited", "exitCode": 0, "alreadyExited": True, "droppedFrom": 7}
    parsed = ProcResult.from_reply("vps", reply)
    assert (parsed.already_exited, parsed.dropped_from) == (True, 7)
    with pytest.raises(AgentProtocolError):
        ProcResult.from_reply("vps", {"pid": 3, "state": "exited", "droppedFrom": "seven"})


GAP = "no longer kept; the output buffer holds the last 8 MiB.]"


def test_render_read_names_the_lines_the_buffer_dropped():
    page = result(
        output="4200\n4201", start_line=4200, lines_read=2, total_lines=10_000, remaining=7798, dropped_from=10
    )
    assert render_read(page, 10, None, 10_000) == (
        "[Reading 2 lines from line 4200 (total: 10000 lines, 7798 remaining)]\n"
        f"[Lines 10 to 4199 are {GAP}\n"
        "4200\n4201\n"
        "[7798 more lines after these: call read_process_output(pid=42, offset=4202).]\n"
        "[Process 42 finished with exit code 0 after 1.5 s.]"
    )
    one = result(output="4200", start_line=4200, lines_read=1, total_lines=4201, dropped_from=4199)
    assert render_read(one, 4199, None, 10_000).splitlines()[1] == f"[Line 4199 is {GAP}"
    tail = result(output="4200", start_line=4200, lines_read=1, total_lines=4201, dropped_from=0)
    assert render_read(tail, -9000, None, 10_000).splitlines()[:2] == [
        "[Reading last 1 lines from line 4200 (total: 4201 lines, 0 remaining)]",
        f"[Lines 0 to 4199 are {GAP}",
    ]
    new = result(output="4200\n", start_line=4200, lines_read=1, total_lines=4201, dropped_from=12)
    assert render_read(new, 0, None, 10_000).splitlines()[:3] == [
        "[Reading 1 new lines from line 4200 (total: 4201 lines, 0 remaining)]", f"[Lines 12 to 4199 are {GAP}", "4200"
    ]
    kept = result(output="4200", start_line=4200, lines_read=1, total_lines=4201, dropped_from=4200)
    assert "no longer kept" not in render_read(kept, 4200, None, 10_000)


def test_start_and_interact_name_the_lines_the_buffer_dropped():
    flood = result(output="900\n901\n", start_line=900, lines_read=2, total_lines=902, dropped_from=0)
    assert render_start("vps", flood, None, 10_000).startswith(
        f'Process started with PID 42 on device "vps".\nInitial output:\n[Lines 0 to 899 are {GAP}\n900\n901\n'
    )
    assert render_interact(flood, None, 10_000).startswith(f"[Lines 0 to 899 are {GAP}\n900\n901\n")


def test_render_sessions():
    sessions = [
        {"pid": 1, "command": "sleep 9", "state": "running", "blocked": False, "runtimeMs": 2000},
        {"pid": 2, "command": "python3 -i", "state": "waiting_for_input", "blocked": True, "runtimeMs": 500},
        {"pid": 3, "command": "true", "state": "exited", "blocked": False, "runtimeMs": 10, "exitCode": 0},
    ]
    text = render_sessions("vps", sessions, [ProcessHandle("vps", 9, "old", "make", ended=1.0)])
    assert text.splitlines() == [
        'Sessions on device "vps":',
        "PID: 1, Blocked: false, State: running, Runtime: 2.0 s, Command: sleep 9",
        "PID: 2, Blocked: true, State: waiting_for_input, Runtime: 0.5 s, Command: python3 -i",
        "PID: 3, Blocked: false, State: exited (code 0), Runtime: 0.0 s, Command: true",
        "Ended since the hub started them (the agent restarted or cleaned them up): PID 9 (make)",
    ]
    assert render_sessions("vps", [], []) == 'No sessions on device "vps".'


def test_ended_handles():
    handles = [ProcessHandle("vps", 1, "b2", "a"), ProcessHandle("vps", 2, "b1", "b"), ProcessHandle("vps", 3, "b2", "c")]
    assert [h.pid for h in ended_handles(handles, "b2", {1})] == [2, 3]


def test_render_processes():
    rows = [
        {"pid": 1, "ppid": 0, "cpu": 0.5, "mem": 1.25, "rssKb": 100, "user": "root", "command": "systemd"},
        {"pid": 77, "ppid": 1, "cpu": 0, "mem": 0, "rssKb": 0, "user": "alice", "command": "sleep"},
    ]
    lines = render_processes("vps", rows, {77}).splitlines()
    assert lines[0] == 'Processes on device "vps" (2):'
    assert lines[1].split() == ["PID", "PPID", "USER", "CPU%", "MEM%", "RSS_KB", "COMMAND"]
    assert lines[2].split() == ["1", "0", "root", "0.5", "1.2", "100", "systemd"]
    assert lines[3].split() == ["77", "1", "alice", "0.0", "0.0", "0", "sleep", "[session]"]


def test_render_kill():
    assert render_kill("vps", 5, {"killed": [5], "session": True}).startswith("Killed process session 5 on device")
    assert render_kill("vps", 5, {"killed": [6, 5], "session": False}) == (
        'Killed process 5 on device "vps" and 1 descendant (6).'
    )
    assert render_kill("vps", 5, {"killed": [5], "session": False}) == 'Killed process 5 on device "vps".'


def test_a_process_reply_without_pid_or_state_is_a_protocol_error():
    with pytest.raises(AgentProtocolError, match="missing pid or state"):
        ProcResult.from_reply("vps", {"output": "x"})
    parsed = ProcResult.from_reply("vps", {"pid": 3, "state": "exited", "exitCode": 0, "bootId": "b"})
    assert (parsed.pid, parsed.state, parsed.exit_code, parsed.output) == (3, "exited", 0, "")


def test_render_exited_input():
    text = render_exited_input("vps", result(exit_code=143, output="bye\n"))
    assert text == 'Process 42 on device "vps" has already exited (exit code 143); the input was not sent. Its last output:\nbye\n'
    assert render_exited_input("vps", result()).endswith("the input was not sent.")


FAKE_GITHUB = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2H1g0"
FAKE_ANTHROPIC = "sk-ant-api03-" + "Qw3rTy" * 15
FAKE_HEX = "3f9a" * 16


@pytest.mark.parametrize(
    "command, label",
    [
        ("sleep 300", "sleep"),
        ("python3 -i", "python3"),
        ("python3.12 -c 'print(1)'", "python3.12"),
        ("g++ -o x x.cc", "g++"),
        ("GITHUB_TOKEN=ghp_secret gh api user", "gh"),
        ("/usr/local/bin/tool --token abc", "tool"),
        ('MSG="hello world" make test', "make"),
        ('PASSWORD="hunter2 again" deploy', "deploy"),
        ("NAME='it''s' x", "x"),
        ('UNBALANCED="oops prog', "prog"),
        ("true;pwd", PROGRAM_PLACEHOLDER),
        ("(cd /tmp && make)", PROGRAM_PLACEHOLDER),
        ("echo $(cat token)", "echo"),
        (f"{FAKE_GITHUB} --version", PROGRAM_PLACEHOLDER),
        (f"{FAKE_ANTHROPIC} run", PROGRAM_PLACEHOLDER),
        (f"{FAKE_HEX} --help", PROGRAM_PLACEHOLDER),
        ("A=1 B=2", PROGRAM_PLACEHOLDER),
        ("   ", PROGRAM_PLACEHOLDER),
    ],
)
def test_program_label_is_an_executable_name_or_the_placeholder(command, label):
    assert program_label(command) == label


def test_the_store_keeps_no_token_in_place_of_a_program(tmp_path):
    store = HandleStore.in_dir(tmp_path)
    store.add_process("vps", 5, "b1", f"{FAKE_GITHUB} --version")
    assert store.processes(5) == [ProcessHandle("vps", 5, "b1", PROGRAM_PLACEHOLDER)]
    assert FAKE_GITHUB.encode() not in (tmp_path / FILE_NAME).read_bytes()


def test_render_sessions_names_ended_handles_by_pid_and_label():
    ended = [ProcessHandle("vps", 9, "old", PROGRAM_PLACEHOLDER, ended=1.0), ProcessHandle("vps", 10, "old", "sleep", ended=1.0)]
    assert render_sessions("vps", [], ended).splitlines()[1] == (
        f"Ended since the hub started them (the agent restarted or cleaned them up): PID 9 ({PROGRAM_PLACEHOLDER}), "
        "PID 10 (sleep)"
    )
