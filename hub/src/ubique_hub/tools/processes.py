"""Process tools: start_process, interact_with_process, read_process_output, force_terminate,
list_sessions, list_processes, kill_process.

Sessions run in a PTY on the device (the agent's /v1/proc endpoints). Claude addresses them by PID; the
hub's handle map (proc_handles) remembers which device and agent boot each PID belongs to, so the tools
that take a PID are hub tools that route by that map when deviceId is omitted (see proc_route).

Waits: timeout_ms defaults to 3000 ms, as in Desktop Commander, and larger values are honoured up to
the call's wall-time budget. The hub sends extra prompt patterns with every start and input, for
prompts the agent's own list misses.

A REPL that is still working on an input keeps its old prompt as the last line of its output, so the
agent reports it as waiting for input. When interact_with_process sees no output after an input, the
handle records the output's line count; read_process_output reports the process as running until
output arrives after that point.
"""

import asyncio
import time
from dataclasses import replace

from ubique_hub.errors import AgentInternalError, HubError, ToolInputError
from ubique_hub.proc_format import (
    RUNNING,
    WAITING,
    ProcResult,
    Timing,
    ended_handles,
    quiet_after_input,
    render_exited_input,
    render_interact,
    render_kill,
    render_processes,
    render_read,
    render_sessions,
    render_start,
    render_terminate,
)
from ubique_hub.proc_handles import Handles
from ubique_hub.proc_route import (
    Target,
    check_boot,
    line_limit,
    positive_or,
    process_exited,
    process_target,
    session_call,
    store_of,
    wait_ms,
    whole_number,
)
from ubique_hub.budget import truncate_text
from ubique_hub.tools import ToolCall, tool

HUB_PROMPTS = (
    r"^(?:(?:>>>|\.\.\.) )+$",  # Python prints a new prompt on the same line when a statement has no output
    r"^(?:> )+$",  # the same for node and R
    r"^\s+\.\.\.: ?$",  # IPython continuation
    r"^iex\(\d+\)> ?$",  # Elixir
    r"^\((?:gdb|lldb)\) ?$",  # debuggers
    r"^[\w.-]+:\d+(?:\[\d+\])?> ?$",  # redis-cli
)
"""Prompt patterns (Go regexp syntax) the hub adds to the agent's built-in list."""

OUTPUT_OVERHEAD = 1000
"""Characters of the response budget kept for the header, notes and status line around the output."""


class ProcessExited(HubError):
    """Input sent to a process that has already exited."""


def room(call: ToolCall) -> int:
    return max(200, call.budget.response_chars - OUTPUT_OVERHEAD)


def timing(call: ToolCall, started: float, wait: int) -> Timing | None:
    if not call.arguments.get("verbose_timing", False):
        return None
    return Timing(call_ms=int((time.monotonic() - started) * 1000), wait_ms=wait)


def check_command(command: str) -> str:
    if command.strip() == "node:local":
        raise ToolInputError(
            "node:local (stateless Node.js on the MCP server) is not available in Ubique. "
            "Start an interactive Node.js session on the device with start_process(\"node -i\") instead."
        )
    return command


@tool("start_process")
async def start_process(call: ToolCall) -> str:
    command = check_command(call.arguments["command"])
    wait, started = wait_ms(call), time.monotonic()
    reply = await call.client.proc_start(
        call.budget,
        command=command,
        shell=call.arguments.get("shell", ""),
        wait_ms=wait,
        length=line_limit(call),
        prompts=list(HUB_PROMPTS),
    )
    res = ProcResult.from_reply(call.device.id, reply)
    await store_of(call).add_process(call.device.id, res.pid, res.boot_id, command)
    return render_start(call.device.id, res, timing(call, started, wait), room(call))


@tool("interact_with_process", on_device=False)
async def interact_with_process(call: ToolCall) -> str:
    pid = whole_number("pid", call.arguments["pid"])
    store = store_of(call)
    target = await process_target(call, store, pid)
    wait, started = wait_ms(call), time.monotonic()
    try:
        reply = await session_call(
            call,
            store,
            target,
            pid,
            target.client.proc_input,
            input=call.arguments["input"],
            wait_ms=wait,
            wait_for_prompt=call.arguments.get("wait_for_prompt", True),
            prompts=list(HUB_PROMPTS),
            length=line_limit(call),
        )
    except AgentInternalError as e:
        if not isinstance(e.result, dict):
            raise
        raise ProcessExited(render_exited_input(target.device.id, ProcResult.from_reply(target.device.id, e.result))) from None
    res = ProcResult.from_reply(target.device.id, reply)
    quiet_line = res.total_lines if quiet_after_input(res) else None
    await store.set_input_line(target.device.id, pid, quiet_line)
    return render_interact(res, timing(call, started, wait), room(call))


async def busy_after_input(store: Handles, target: Target, pid: int, res: ProcResult, offset: int) -> ProcResult:
    """res, but running rather than waiting while nothing has arrived since an input that had no output
    yet: the prompt the agent sees is the one from before the input."""
    if target.input_line is None:
        return res
    if res.total_lines > target.input_line or (offset == 0 and res.output):
        await store.set_input_line(target.device.id, pid, None)
        return res
    return replace(res, state=RUNNING) if res.state == WAITING else res


@tool("read_process_output", on_device=False)
async def read_process_output(call: ToolCall) -> str:
    pid = whole_number("pid", call.arguments["pid"])
    offset = whole_number("offset", call.arguments.get("offset", 0))
    length = positive_or("length", call.arguments.get("length"), line_limit(call))
    store = store_of(call)
    target = await process_target(call, store, pid)
    wait, started = wait_ms(call), time.monotonic()
    reply = await session_call(
        call, store, target, pid, target.client.proc_output, offset=offset, length=length, wait_ms=wait
    )
    res = await busy_after_input(store, target, pid, ProcResult.from_reply(target.device.id, reply), offset)
    return render_read(res, offset, timing(call, started, wait), room(call))


@tool("force_terminate", on_device=False)
async def force_terminate(call: ToolCall) -> str:
    pid = whole_number("pid", call.arguments["pid"])
    store = store_of(call)
    target = await process_target(call, store, pid)
    reply = await session_call(call, store, target, pid, target.client.proc_terminate)
    res = ProcResult.from_reply(target.device.id, reply)
    if res.already_exited:
        raise process_exited(target.device.id, pid, res.exit_code, "nothing was terminated")
    return render_terminate(res)


@tool("list_sessions")
async def list_sessions(call: ToolCall) -> str:
    reply = await call.client.proc_sessions(call.budget)
    sessions = list(reply.get("sessions") or [])
    store = store_of(call)
    live = {s.get("pid") for s in sessions}
    handles = await store.device_processes(call.device.id)
    ended = [h for h in ended_handles(handles, str(reply.get("bootId", "")), live) if h.ended is None]
    await store.mark_ended(call.device.id, [h.pid for h in ended])
    text = render_sessions(call.device.id, sessions, ended)
    return truncate_text(text, call.budget.response_chars, "End sessions you no longer need with force_terminate.")


@tool("list_processes")
async def list_processes(call: ToolCall) -> str:
    listing, sessions = await asyncio.gather(call.client.ps_list(call.budget), call.client.proc_sessions(call.budget))
    session_pids = {s.get("pid") for s in sessions.get("sessions") or []}
    text = render_processes(call.device.id, list(listing.get("processes") or []), session_pids)
    return truncate_text(text, call.budget.response_chars, "Use start_process with ps or pgrep to filter the list.")


@tool("kill_process", on_device=False)
async def kill_process(call: ToolCall) -> str:
    pid = whole_number("pid", call.arguments["pid"])
    store = store_of(call)
    target = await process_target(call, store, pid)
    if target.known:
        await check_boot(call, store, target, pid)
    reply = await target.client.ps_kill(call.budget, pid=pid)
    if not reply.get("session") and pid not in (reply.get("killed") or []):
        raise ToolInputError(f'No process {pid} is running on device "{target.device.id}".')
    return render_kill(target.device.id, pid, reply)
