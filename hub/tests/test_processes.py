"""Process tools through MCP (the way Claude calls them) against real temporary agents.

Every test that starts a long-running session ends it, because the shared `hub` fixture's agent is
used by other test files too.
"""

import json
import os
import re
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from conftest import (
    AGENT_DIR,
    GO_PATH,
    STARTUP_TIMEOUT_S,
    AgentHandle,
    HubHandle,
    die_with_this_process,
    launch_agent,
    launch_hub,
)
from ubique_hub.audit import CallRecord
from ubique_hub.proc_handles import HandleStore

PID = re.compile(r"Process started with PID (\d+)")


class RecordingSink:
    """An audit sink that keeps every CallRecord, so tests can see what the pipeline recorded."""

    def __init__(self) -> None:
        self.records: list[CallRecord] = []

    async def record(self, record: CallRecord) -> None:
        self.records.append(record)

    async def close(self) -> None:
        return None

    def devices(self, tool: str) -> list[str | None]:
        return [r.device_id for r in self.records if r.tool == tool]


@pytest.fixture
def recorded(monkeypatch) -> RecordingSink:
    """Hubs made after this fixture audit into a RecordingSink."""
    sink = RecordingSink()
    monkeypatch.setattr("ubique_hub.server.create_sink", lambda settings: sink)
    return sink


def started_pid(reply) -> int:
    assert not reply.is_error, reply.text
    found = PID.search(reply.text)
    assert found, reply.text
    return int(found.group(1))


def read_until(hub, pid: int, needle: str, seconds: float = 15.0, **args) -> str:
    """read_process_output until needle shows up; returns everything read."""
    seen = ""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        reply = hub.call("read_process_output", pid=pid, **args)
        assert not reply.is_error, reply.text
        seen += reply.text
        if needle in seen:
            return seen
    raise AssertionError(f"{needle!r} never arrived; got {seen!r}")


# --- start_process -------------------------------------------------------------------------------


def test_a_one_shot_command_returns_its_output_and_exit_code(hub, workspace):
    (workspace / "marker.txt").write_text("x")
    reply = hub.call("start_process", command=f"echo hello-ubique; ls {workspace}")
    pid = started_pid(reply)
    assert "hello-ubique" in reply.text
    assert "marker.txt" in reply.text
    assert f"[Process {pid} finished with exit code 0" in reply.text
    assert 'on device "test"' in reply.text


def test_uname_runs_through_the_login_shell(hub):
    reply = hub.call("start_process", command="uname -a")
    started_pid(reply)
    assert "Linux" in reply.text
    assert "finished with exit code 0" in reply.text


def test_a_failing_command_reports_its_exit_code(hub):
    reply = hub.call("start_process", command="echo oops >&2; exit 3")
    started_pid(reply)
    assert "oops" in reply.text
    assert "finished with exit code 3" in reply.text


def test_a_blocked_command_is_refused_by_the_device_policy(hub):
    reply = hub.call("start_process", command="shutdown -h now")
    assert reply.is_error
    assert 'command "shutdown" is blocked' in reply.text
    assert "policy" in reply.text


def test_node_local_is_not_available(hub):
    reply = hub.call("start_process", command="node:local")
    assert reply.is_error
    assert "node:local" in reply.text
    assert "node -i" in reply.text


def test_the_shell_argument_picks_the_shell(hub):
    reply = hub.call("start_process", command="echo $0", shell="/bin/sh")
    started_pid(reply)
    assert "/bin/sh" in reply.text


def test_verbose_timing_adds_the_exit_reason_and_durations(hub):
    reply = hub.call("start_process", command="echo timed", verbose_timing=True)
    started_pid(reply)
    assert "Timing:" in reply.text
    assert "exit reason: process_exit" in reply.text
    assert "wait limit: 3000 ms" in reply.text
    plain = hub.call("start_process", command="echo untimed")
    assert "Timing:" not in plain.text


def test_a_long_command_returns_early_with_its_pid_and_later_output_is_readable(hub):
    began = time.monotonic()
    reply = hub.call("start_process", command="sleep 4; echo done", timeout_ms=500)
    took = time.monotonic() - began
    pid = started_pid(reply)
    assert took < 3, took
    assert f"[Process {pid} is still running" in reply.text
    assert "read_process_output" in reply.text
    seen = read_until(hub, pid, "done")
    assert "finished with exit code 0" in seen


def test_sleep_120_returns_after_the_default_three_second_wait(hub):
    began = time.monotonic()
    reply = hub.call("start_process", command="sleep 120; echo done")
    took = time.monotonic() - began
    pid = started_pid(reply)
    try:
        assert took < 5, took
        assert "still running" in reply.text
    finally:
        hub.call("force_terminate", pid=pid)


def test_a_larger_timeout_is_honoured(hub):
    began = time.monotonic()
    reply = hub.call("start_process", command="sleep 4; echo done", timeout_ms=10000)
    took = time.monotonic() - began
    started_pid(reply)
    assert 3.5 < took < 9, took
    assert "done" in reply.text
    assert "finished with exit code 0" in reply.text


def test_the_wall_time_budget_shortens_the_wait(make_hub, real_agent):
    small = make_hub(real_agent, wall_time_s=2)
    began = time.monotonic()
    reply = small.call("start_process", command="sleep 30", timeout_ms=30000)
    took = time.monotonic() - began
    pid = started_pid(reply)
    try:
        assert took < 2, took
        assert "still running" in reply.text
    finally:
        small.call("force_terminate", pid=pid)


def test_initial_output_is_limited_by_file_read_line_limit_and_the_rest_is_readable(hub):
    reply = hub.call("start_process", command="seq 1 1500")
    pid = started_pid(reply)
    assert "\n1000\n" in reply.text
    assert "\n1001\n" not in reply.text
    assert "500 more lines" in reply.text
    rest = hub.call("read_process_output", pid=pid)
    assert rest.text.startswith("[Reading 500 new lines from line 1000 (total: 1500 lines, 0 remaining)]")
    assert "\n1001\n" in rest.text and "1500" in rest.text


# --- interact_with_process -----------------------------------------------------------------------


def test_python_repl_two_rounds_then_force_terminate(hub):
    reply = hub.call("start_process", command="python3 -i")
    pid = started_pid(reply)
    assert "Python 3" in reply.text
    assert f'[Process {pid} is waiting for input (prompt ">>>")' in reply.text

    first = hub.call("interact_with_process", pid=pid, input="x = 6 * 7")
    assert not first.is_error, first.text
    assert "(no output)" in first.text
    assert "waiting for input" in first.text

    began = time.monotonic()
    second = hub.call("interact_with_process", pid=pid, input="print(x + 1)")
    assert time.monotonic() - began < 2.5
    assert second.text.startswith("43\n")
    assert ">>>" not in second.text.split("[")[0]

    loop = hub.call("interact_with_process", pid=pid, input="for i in range(2):\n    print(i)\n\n")
    assert loop.text.startswith("0\n1\n"), loop.text

    ended = hub.call("force_terminate", pid=pid)
    assert not ended.is_error, ended.text
    assert f"Process {pid} terminated" in ended.text
    after = hub.call("interact_with_process", pid=pid, input="print(1)")
    assert after.is_error
    assert "has already exited" in after.text


def test_interact_without_waiting_for_a_prompt_returns_quickly(hub):
    pid = started_pid(hub.call("start_process", command="python3 -i"))
    try:
        began = time.monotonic()
        reply = hub.call("interact_with_process", pid=pid, input="import time; time.sleep(5)", wait_for_prompt=False)
        assert time.monotonic() - began < 2
        assert not reply.is_error
        assert "still running" in reply.text
    finally:
        hub.call("force_terminate", pid=pid)


def test_interact_verbose_timing(hub):
    pid = started_pid(hub.call("start_process", command="python3 -i"))
    try:
        reply = hub.call("interact_with_process", pid=pid, input="print('t')", verbose_timing=True)
        assert "exit reason: early_exit_quick_pattern" in reply.text
    finally:
        hub.call("force_terminate", pid=pid)


# --- read_process_output -------------------------------------------------------------------------


def test_read_process_output_does_not_call_a_busy_repl_ready(hub):
    pid = started_pid(hub.call("start_process", command="python3 -i"))
    try:
        busy = hub.call("interact_with_process", pid=pid, input="import time; time.sleep(4); print('woke')", timeout_ms=300)
        assert f"[Process {pid} is still running" in busy.text
        for arguments in ({"timeout_ms": 300}, {"offset": -1}, {"offset": 1}):
            read = hub.call("read_process_output", pid=pid, **arguments)
            assert not read.is_error, read.text
            assert "waiting for input" not in read.text, (arguments, read.text)
            assert f"[Process {pid} is still running" in read.text, arguments
        assert "woke" in read_until(hub, pid, "woke")
        ready = hub.call("read_process_output", pid=pid, timeout_ms=300)
        assert f"[Process {pid} is waiting for input" in ready.text
    finally:
        hub.call("force_terminate", pid=pid)


def test_read_process_output_pages_by_line(hub):
    pid = started_pid(hub.call("start_process", command="for i in $(seq 1 30); do echo line$i; done"))
    middle = hub.call("read_process_output", pid=pid, offset=5, length=3)
    assert middle.text.startswith("[Reading 3 lines from line 5 (total: 30 lines, 22 remaining)]\n")
    assert "line6\nline7\nline8\n" in middle.text
    assert "line9" not in middle.text
    assert "offset=8" in middle.text

    tail = hub.call("read_process_output", pid=pid, offset=-2)
    assert tail.text.startswith("[Reading last 2 lines from line 28 (total: 30 lines, 0 remaining)]\n")
    assert "line29\nline30\n" in tail.text

    nothing = hub.call("read_process_output", pid=pid, timeout_ms=100)
    assert nothing.text.startswith("[No new output (total: 30 lines)]")
    assert "finished with exit code 0" in nothing.text


def test_a_fractional_timeout_is_rounded_up(hub):
    reply = hub.call("start_process", command="echo timed", timeout_ms=1500.5, verbose_timing=True)
    started_pid(reply)
    assert "wait limit: 1501 ms" in reply.text


@pytest.mark.parametrize(
    "tool, arguments, name",
    [
        ("read_process_output", {"pid": 1.5}, "pid"),
        ("read_process_output", {"pid": 1, "offset": 0.5}, "offset"),
        ("read_process_output", {"pid": 1, "length": 2.5}, "length"),
        ("force_terminate", {"pid": 7.25}, "pid"),
        ("kill_process", {"pid": 7.25}, "pid"),
        ("interact_with_process", {"pid": 7.25, "input": "x"}, "pid"),
    ],
)
def test_pids_offsets_and_lengths_must_be_whole(hub, tool, arguments, name):
    reply = hub.call(tool, **arguments)
    assert reply.is_error
    assert f"{name} must be a whole number" in reply.text


def test_read_process_output_rejects_a_fractional_pid(hub):
    reply = hub.call("read_process_output", pid=12.5)
    assert reply.is_error
    assert "pid must be a whole number" in reply.text


def test_an_unknown_pid_is_a_clear_error(hub):
    reply = hub.call("read_process_output", pid=999999)
    assert reply.is_error
    assert "no such process session" in reply.text


def test_output_beyond_the_response_budget_is_cut_with_an_offset_to_continue(make_hub, real_agent):
    small = make_hub(real_agent, response_chars=5000)
    pid = started_pid(small.call("start_process", command="for i in $(seq 1 300); do echo line-$i-xxxxxxxxxxxxxxxxxxxxxxxxx; done"))
    reply = small.call("read_process_output", pid=pid, offset=1, length=300)
    assert len(reply.text) <= 5000
    found = re.search(r"read_process_output\(pid=\d+, offset=(\d+)\)", reply.text)
    assert found, reply.text[-400:]
    following = int(found.group(1))
    last_shown = re.findall(r"line-(\d+)-", reply.text)[-1]
    assert following == int(last_shown)
    rest = small.call("read_process_output", pid=pid, offset=following, length=2)
    assert f"line-{following + 1}-" in rest.text


def test_a_line_longer_than_the_budget_says_its_rest_cannot_be_paged(make_hub, real_agent):
    small = make_hub(real_agent, response_chars=3000)
    reply = small.call("start_process", command="python3 -c \"print('x' * 8000); print('after')\"")
    pid = started_pid(reply)
    assert len(reply.text) <= 3000
    assert "[Line 0 has 8,000 characters; only the first" in reply.text
    assert "read_process_output cannot return the rest of a line" in reply.text
    assert f"read_process_output(pid={pid}, offset=1)" in reply.text
    assert "for the rest" not in reply.text
    rest = small.call("read_process_output", pid=pid, offset=1, length=1)
    assert rest.text.splitlines()[1] == "after"


# --- output the buffer no longer keeps -----------------------------------------------------------

GAP = "no longer kept; the output buffer holds the last 8 MiB.]"


@pytest.fixture(scope="module")
def small_buffer(tmp_path_factory) -> Iterator[tuple[HubHandle, AgentHandle]]:
    """A hub in front of an agent built with -tags ubique_small_buffer, whose sessions keep their last
    64 KiB of output instead of 8 MiB, so a test passes the limit without writing 8 MiB. It is built
    from agent/ even when UBIQUE_TEST_AGENT names another agent."""
    binary = tmp_path_factory.mktemp("small-buffer-bin") / "ubique-agent"
    env = {**os.environ, "PATH": f"{GO_PATH}:{os.environ.get('PATH', '')}", "GOTOOLCHAIN": "local"}
    build = subprocess.run(
        ["go", "build", "-tags", "ubique_small_buffer", "-o", str(binary), "./cmd/ubique-agent"],
        cwd=AGENT_DIR, env=env, capture_output=True, text=True,
    )
    if build.returncode != 0:
        pytest.fail(f"go build -tags ubique_small_buffer failed:\n{build.stderr}")
    agent = launch_agent(binary, tmp_path_factory.mktemp("agent-small"), "small")
    hub = launch_hub(tmp_path_factory.mktemp("hub-small"), (agent,))
    yield hub, agent
    hub.stop()
    agent.stop()


def numbers(first: int, count: int) -> str:
    """Lines first to first+count-1 of output whose line n holds the number n."""
    return "".join(f"{n}\n" for n in range(first, first + count))


def test_paging_after_the_buffer_dropped_lines_uses_the_true_line_numbers(small_buffer):
    hub, _ = small_buffer
    total = 50_000
    start = hub.call("start_process", command=f"seq 0 {total - 1}", timeout_ms=10_000)
    pid = started_pid(start)
    assert "finished with exit code 0" in start.text
    gap = re.search(rf"Initial output:\n\[Lines 0 to (\d+) are {re.escape(GAP)}\n", start.text)
    assert gap, start.text[:500]
    kept = int(gap.group(1)) + 1
    assert start.text[gap.end():].startswith(numbers(kept, 3))

    remaining = total - kept - 5
    middle = hub.call("read_process_output", pid=pid, offset=10, length=5)
    assert middle.text.startswith(
        f"[Reading 5 lines from line {kept} (total: {total} lines, {remaining} remaining)]\n"
        f"[Lines 10 to {kept - 1} are {GAP}\n"
        + numbers(kept, 5)
        + f"[{remaining} more lines after these: call read_process_output(pid={pid}, offset={kept + 5}).]\n"
    ), middle.text

    following = hub.call("read_process_output", pid=pid, offset=kept + 5, length=5)
    assert following.text.startswith(
        f"[Reading 5 lines from line {kept + 5} (total: {total} lines, {remaining - 5} remaining)]\n"
        + numbers(kept + 5, 5)
    ), following.text
    assert "no longer kept" not in following.text

    tail = hub.call("read_process_output", pid=pid, offset=-(total + 10), length=3)
    assert tail.text.startswith(
        f"[Reading last 3 lines from line {kept} (total: {total} lines, {total - kept - 3} remaining)]\n"
        f"[Lines 0 to {kept - 1} are {GAP}\n" + numbers(kept, 3)
    ), tail.text

    end = hub.call("read_process_output", pid=pid, offset=-3)
    assert end.text.startswith(
        f"[Reading last 3 lines from line {total - 3} (total: {total} lines, 0 remaining)]\n" + numbers(total - 3, 3)
    ), end.text
    assert "no longer kept" not in end.text


def test_new_output_dropped_before_it_was_read_is_named(small_buffer):
    hub, agent = small_buffer
    gate = agent.workspace / f"gate-{uuid.uuid4().hex[:8]}"
    command = f"echo first; while [ ! -e {gate} ]; do sleep 0.02; done; seq 1 50000"
    start = hub.call("start_process", command=command, timeout_ms=500)
    pid = started_pid(start)
    seen = start.text
    for _ in range(20):
        if "first\n" in seen:
            break
        seen += hub.call("read_process_output", pid=pid, timeout_ms=300).text
    assert "first\n" in seen
    gate.touch()

    new = hub.call("read_process_output", pid=pid, timeout_ms=10_000)
    header = re.match(r"\[Reading 1000 new lines from line (\d+) \(total: 50001 lines, (\d+) remaining\)\]\n", new.text)
    assert header, new.text[:500]
    kept = int(header.group(1))
    assert kept > 1
    assert int(header.group(2)) == 50_001 - kept - 1000
    assert new.text[header.end():].startswith(f"[Lines 1 to {kept - 1} are {GAP}\n" + numbers(kept, 3)), new.text[:500]

    more = hub.call("read_process_output", pid=pid, timeout_ms=1000)
    assert more.text.startswith(f"[Reading 1000 new lines from line {kept + 1000} (total: 50001 lines, ")
    assert more.text.split("\n", 1)[1].startswith(numbers(kept + 1000, 3))
    assert "no longer kept" not in more.text


def test_output_after_an_input_dropped_before_the_reply_is_named(small_buffer):
    hub, _ = small_buffer
    pid = started_pid(hub.call("start_process", command="read x; seq 0 49999", timeout_ms=300))
    reply = hub.call("interact_with_process", pid=pid, input="go", timeout_ms=10_000)
    assert not reply.is_error, reply.text
    gap = re.match(rf"\[Lines 0 to (\d+) are {re.escape(GAP)}\n", reply.text)
    assert gap, reply.text[:500]
    kept = int(gap.group(1)) + 1
    assert reply.text[gap.end():].startswith(numbers(kept, 3))
    assert f"more lines are waiting: read them with read_process_output(pid={pid}).]" in reply.text
    assert f"[Process {pid} finished with exit code 0" in reply.text


# --- sessions and processes ----------------------------------------------------------------------


def test_list_sessions_and_list_processes_show_a_running_session(hub):
    pid = started_pid(hub.call("start_process", command="sleep 300", timeout_ms=200))
    try:
        sessions = hub.call("list_sessions")
        assert not sessions.is_error, sessions.text
        assert sessions.text.startswith('Sessions on device "test":')
        assert f"PID: {pid}, Blocked: false, State: running, Runtime:" in sessions.text
        assert "Command: sleep 300" in sessions.text

        processes = hub.call("list_processes")
        assert not processes.is_error, processes.text
        assert processes.text.startswith('Processes on device "test" (')
        row = next(line for line in processes.text.splitlines() if line.split()[:1] == [str(pid)])
        assert "sleep" in row and "[session]" in row
    finally:
        hub.call("force_terminate", pid=pid)
    after = hub.call("list_sessions")
    assert f"PID: {pid}, Blocked: false, State: exited (code 143)" in after.text


def test_kill_process_on_a_session_kills_its_process_group(hub):
    pid = started_pid(hub.call("start_process", command="sleep 300 & sleep 301", timeout_ms=300))
    reply = hub.call("kill_process", pid=pid)
    assert not reply.is_error, reply.text
    assert f"Killed process session {pid}" in reply.text
    seen = read_until(hub, pid, "finished with exit code 137", offset=-1)
    assert "exit code 137" in seen


def test_kill_process_refuses_a_session_that_already_exited(hub):
    pid = started_pid(hub.call("start_process", command="echo done"))
    reply = hub.call("kill_process", pid=pid)
    assert reply.is_error
    assert f'Process {pid} on device "test" has already exited (exit code 0)' in reply.text


def test_force_terminate_on_a_process_that_already_exited_terminates_nothing(hub):
    pid = started_pid(hub.call("start_process", command="true"))
    reply = hub.call("force_terminate", pid=pid)
    assert reply.is_error
    assert (
        f'Process {pid} on device "test" has already exited (exit code 0); nothing was terminated. '
        "Its output stays readable with read_process_output."
    ) in reply.text
    assert "terminated (exit code" not in reply.text


def test_kill_process_refuses_a_recorded_pid_the_agent_no_longer_has(make_hub, start_agent):
    """A session the agent cleaned up on the same boot: its PID may now belong to anything."""
    agent = start_agent("swept")
    hub = make_hub(agent)
    victim = subprocess.Popen(["sleep", "300"], start_new_session=True)
    try:
        HandleStore.in_dir(hub.settings.state_dir).add_process("swept", victim.pid, agent_boot(agent), "sleep 300")
        reply = hub.call("kill_process", pid=victim.pid)
        assert reply.is_error
        assert f'Process {victim.pid} on device "swept" has ended and the agent no longer keeps it' in reply.text
        assert victim.poll() is None, "the unrelated process is still running"
        assert hub.call("kill_process", pid=victim.pid).is_error, "still refused"
    finally:
        victim.kill()
        victim.wait()


def test_kill_process_on_a_plain_process(hub):
    reply = hub.call("start_process", command="trap '' HUP; sleep 302 >/dev/null 2>&1 & echo child=$!")
    child = int(re.search(r"child=(\d+)", reply.text).group(1))
    killed = hub.call("kill_process", pid=child)
    assert not killed.is_error, killed.text
    assert f"Killed process {child}" in killed.text
    again = hub.call("kill_process", pid=child)
    assert again.is_error
    assert f"No process {child}" in again.text


# --- the handle map: hub restarts and agent restarts ---------------------------------------------


def restart(agent: AgentHandle) -> None:
    """Stop agent and start it again on the same port, so it comes back with a new boot ID."""
    root = agent.token_file.parent
    config_path = root / "config.json"
    config = json.loads(config_path.read_text())
    config["listen"] = f"{agent.host}:{agent.port}"
    config_path.write_text(json.dumps(config))
    agent.stop()
    binary = agent.process.args[0]
    with agent.log_file.open("ab") as log:
        agent.process = subprocess.Popen(
            [binary, "serve", "--config", str(config_path)],
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            preexec_fn=die_with_this_process(),
        )
    wait_for_health(agent)


def wait_for_health(agent: AgentHandle) -> None:
    import httpx

    headers = {"Authorization": "Bearer " + agent.token_file.read_text().strip()}
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            if httpx.get(agent.url + "/v1/health", headers=headers, timeout=2).status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.05)
    raise AssertionError(f"the agent did not come back:\n{agent.log_file.read_text()[-2000:]}")


def agent_boot(agent: AgentHandle) -> str:
    import httpx

    headers = {"Authorization": "Bearer " + agent.token_file.read_text().strip()}
    return httpx.get(agent.url + "/v1/health", headers=headers, timeout=5).json()["bootId"]


def ended_message(pid: int, device: str) -> str:
    return f'Process {pid} on device "{device}" ended because the agent restarted'


def test_an_agent_restart_ends_the_session_with_a_clear_message_every_time(make_hub, start_agent):
    agent = start_agent("restarts")
    hub = make_hub(agent)
    pid = started_pid(hub.call("start_process", command="sleep 300", timeout_ms=200))
    store = HandleStore.in_dir(hub.settings.state_dir)
    assert [h.pid for h in store.processes(pid)] == [pid]

    restart(agent)
    for tool, extra in [("read_process_output", {}), ("read_process_output", {}), ("interact_with_process", {"input": "x"}),
                        ("force_terminate", {}), ("kill_process", {})]:
        reply = hub.call(tool, pid=pid, **extra)
        assert reply.is_error, (tool, reply.text)
        assert ended_message(pid, "restarts") in reply.text, (tool, reply.text)
    assert "start_process" in reply.text
    [kept] = store.processes(pid)
    assert kept.ended is not None, "the handle stays, marked ended"


def test_kill_process_does_not_touch_a_reused_pid_after_an_agent_restart(make_hub, start_agent):
    agent = start_agent("restarts-kill")
    hub = make_hub(agent)
    pid = started_pid(hub.call("start_process", command="sleep 300", timeout_ms=200))
    restart(agent)
    reply = hub.call("kill_process", pid=pid)
    assert reply.is_error
    assert ended_message(pid, "restarts-kill") in reply.text


def test_restart_then_start_process_then_kill_process_on_the_old_pid_is_refused(make_hub, start_agent):
    agent = start_agent("restarts-start")
    hub = make_hub(agent)
    old = started_pid(hub.call("start_process", command="sleep 300", timeout_ms=200))
    restart(agent)
    new = started_pid(hub.call("start_process", command="sleep 301", timeout_ms=200))
    try:
        if new != old:
            reply = hub.call("kill_process", pid=old)
            assert reply.is_error
            assert ended_message(old, "restarts-start") in reply.text
            assert ended_message(old, "restarts-start") in hub.call("read_process_output", pid=old).text
    finally:
        hub.call("force_terminate", pid=new)


def test_restart_then_list_sessions_then_kill_process_is_refused(make_hub, start_agent):
    agent = start_agent("restarts-list")
    hub = make_hub(agent)
    pid = started_pid(hub.call("start_process", command="sleep 300", timeout_ms=200))
    restart(agent)
    reply = hub.call("list_sessions")
    assert not reply.is_error, reply.text
    assert f"Ended since the hub started them (the agent restarted or cleaned them up): PID {pid} (sleep)" in reply.text
    killed = hub.call("kill_process", pid=pid)
    assert killed.is_error
    assert ended_message(pid, "restarts-list") in killed.text
    again = hub.call("list_sessions")
    assert "Ended since" not in again.text, "an ended handle is reported once"


def test_an_ended_pid_still_routes_to_its_device_when_two_are_online(make_hub, real_agent, start_agent):
    agent = start_agent("restarts-two")
    two = make_hub(real_agent, agent)
    old = started_pid(two.call("start_process", command="sleep 300", timeout_ms=200, deviceId="restarts-two"))
    restart(agent)
    new = started_pid(two.call("start_process", command="sleep 301", timeout_ms=200, deviceId="restarts-two"))
    try:
        if new != old:
            reply = two.call("read_process_output", pid=old)
            assert reply.is_error
            assert ended_message(old, "restarts-two") in reply.text
    finally:
        two.call("force_terminate", pid=new, deviceId="restarts-two")


def test_a_hub_restart_keeps_a_repl_session_usable(make_hub, real_agent, start_agent, tmp_path):
    other = start_agent("other")
    state = tmp_path / "hub-state"
    first = make_hub(real_agent, other, state_dir=str(state))
    pid = started_pid(first.call("start_process", command="python3 -i", deviceId="test"))
    first.call("interact_with_process", pid=pid, input="kept = 'still here'", deviceId="test")
    first.stop()

    second = make_hub(real_agent, other, state_dir=str(state))
    reply = second.call("interact_with_process", pid=pid, input="print(kept)")
    assert not reply.is_error, reply.text
    assert reply.text.startswith("still here\n")
    ended = second.call("force_terminate", pid=pid)
    assert not ended.is_error, ended.text


def test_an_unknown_pid_with_two_devices_online_needs_a_device_id(make_hub, real_agent, start_agent):
    two = make_hub(real_agent, start_agent("other-2"))
    reply = two.call("read_process_output", pid=999999)
    assert reply.is_error
    assert "deviceId is required" in reply.text


def test_handle_store_file_is_private(hub):
    path = Path(hub.settings.state_dir) / "handles.sqlite3"
    started_pid(hub.call("start_process", command="true"))
    assert path.exists()
    assert path.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("tool", ["force_terminate", "kill_process", "interact_with_process"])
def test_session_tools_route_by_explicit_device_id(hub, tool):
    pid = started_pid(hub.call("start_process", command="sleep 300", timeout_ms=200))
    extra = {"input": "x", "wait_for_prompt": False} if tool == "interact_with_process" else {}
    arguments = {"pid": pid, "deviceId": "test"} | extra
    try:
        reply = hub.call(tool, **arguments)
        assert not reply.is_error, reply.text
    finally:
        hub.call("force_terminate", pid=pid)


def test_calls_routed_by_the_handle_map_are_audited_with_their_device(recorded, make_hub, real_agent, start_agent):
    two = make_hub(real_agent, start_agent("audit-other"))
    pid = started_pid(two.call("start_process", command="sleep 300", timeout_ms=200, deviceId="test"))
    other = started_pid(two.call("start_process", command="sleep 301", timeout_ms=200, deviceId="test"))
    routed = [
        ("read_process_output", {"pid": pid, "timeout_ms": 100}),
        ("interact_with_process", {"pid": pid, "input": "x", "wait_for_prompt": False}),
        ("kill_process", {"pid": other}),
        ("force_terminate", {"pid": pid}),
    ]
    for tool, arguments in routed:
        reply = two.call(tool, **arguments)
        assert not reply.is_error, (tool, reply.text)
        assert recorded.devices(tool) == ["test"], tool
        assert "deviceId" not in recorded.records[-1].arguments
    failed = two.call("read_process_output", pid=999999)
    assert failed.is_error
    assert recorded.records[-1].device_id is None, "nothing was routed: two devices online and no handle"


def test_no_file_in_the_state_dir_holds_a_token_from_a_command(make_hub, real_agent):
    secret = "ghp_" + "Q1w2E3r4T5y6U7i8O9p0A1s2D3f4G5h6J7k8L9z0"
    hub = make_hub(real_agent)
    echoed = started_pid(hub.call("start_process", command=f"echo GITHUB_TOKEN={secret}", timeout_ms=2000))
    as_program = started_pid(hub.call("start_process", command=f"{secret} --version", timeout_ms=2000))
    sleeping = started_pid(hub.call("start_process", command=f"API_TOKEN={secret} sleep 300", timeout_ms=200))
    try:
        hub.call("list_sessions")
        files = [p for p in Path(hub.settings.state_dir).iterdir() if p.is_file()]
        names = {p.name for p in files}
        assert {"handles.sqlite3", "audit.sqlite3-wal", "audit.sqlite3-shm"} <= names, names
        for path in files:
            assert secret.encode() not in path.read_bytes(), path.name

        store = HandleStore.in_dir(hub.settings.state_dir)
        from ubique_hub.proc_handles import PROGRAM_PLACEHOLDER

        labels = [h.program for pid in (echoed, as_program, sleeping) for h in store.processes(pid)]
        assert labels == ["echo", PROGRAM_PLACEHOLDER, "sleep"]
    finally:
        hub.call("force_terminate", pid=sleeping)


def test_handle_store_work_runs_off_the_event_loop(monkeypatch, make_hub, real_agent):
    import threading

    threads: list[str] = []
    original = HandleStore.add_process

    def spy(self, *args):
        threads.append(threading.current_thread().name)
        return original(self, *args)

    monkeypatch.setattr(HandleStore, "add_process", spy)
    hub = make_hub(real_agent)
    for _ in range(2):
        started_pid(hub.call("start_process", command="true"))
    assert len(threads) == 2 and len(set(threads)) == 1, threads
    assert threads[0].startswith("ubique-handles"), threads
