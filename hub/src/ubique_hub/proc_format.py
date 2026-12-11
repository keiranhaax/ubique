"""Pure formatting for the process tools: what Claude reads back from start_process,
interact_with_process, read_process_output, force_terminate, list_sessions, list_processes and
kill_process. Desktop Commander's exact output is not documented; these formats keep its wording where
it is known ("Process started with PID", "[Reading N lines from line X (total: T lines, R remaining)]",
"PID: n, Blocked: b, Runtime: r") and end every reply with one bracketed status line.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ubique_hub.errors import AgentProtocolError
from ubique_hub.proc_handles import ProcessHandle

RUNNING, WAITING, EXITED = "running", "waiting_for_input", "exited"

EXIT_REASONS = {EXITED: "process_exit", WAITING: "early_exit_quick_pattern"}
"""Desktop Commander's names for why a wait ended; anything else is "timeout"."""

_PYTHON_PROMPT = re.compile(r"^(?:(?:>>>|\.\.\.) ?)+$")
_PYTHON_PROMPTS_AT_LINE_START = re.compile(r"^(?:(?:>>>|\.\.\.) )+", re.MULTILINE)


@dataclass(frozen=True)
class ProcResult:
    """The agent's reply for one session (proc/start, input, output, terminate)."""

    pid: int
    boot_id: str
    state: str
    exit_code: int | None
    output: str
    start_line: int
    lines_read: int
    total_lines: int
    remaining: int
    runtime_ms: int
    already_exited: bool = False
    """force_terminate: the process had exited before the request reached the agent (agent 0.3.0 and
    later; older agents never say so)."""
    dropped_from: int | None = None
    """The first line the read asked for that the agent's output buffer no longer keeps: lines
    dropped_from to start_line - 1 are gone. None when every line was kept (or from agents before 0.3.0)."""

    @classmethod
    def from_reply(cls, device_id: str, reply: Mapping[str, Any]) -> "ProcResult":
        try:
            return cls(
                pid=int(reply["pid"]),
                boot_id=str(reply.get("bootId", "")),
                state=str(reply["state"]),
                exit_code=reply.get("exitCode"),
                output=str(reply.get("output", "")),
                start_line=int(reply.get("startLine", 0)),
                lines_read=int(reply.get("linesRead", 0)),
                total_lines=int(reply.get("totalLines", 0)),
                remaining=int(reply.get("remaining", 0)),
                runtime_ms=int(reply.get("runtimeMs", 0)),
                already_exited=reply.get("alreadyExited") is True,
                dropped_from=optional_int(reply.get("droppedFrom")),
            )
        except (KeyError, TypeError, ValueError):
            raise AgentProtocolError(device_id, "the process reply is missing pid or state") from None


def optional_int(value: Any) -> int | None:
    return None if value is None else int(value)


@dataclass(frozen=True)
class Timing:
    """What verbose_timing reports: the hub's own duration for the call and the wait it allowed."""

    call_ms: int
    wait_ms: int


def format_duration(ms: int) -> str:
    if ms < 60_000:
        return f"{ms / 1000:.1f} s"
    if ms < 3_600_000:
        return f"{ms // 60_000} min {ms % 60_000 // 1000} s"
    return f"{ms // 3_600_000} h {ms % 3_600_000 // 60_000} min"


def split_prompt(output: str, state: str) -> tuple[str, str | None]:
    """When the process waits for input, its unfinished last line is the prompt: return the output
    without it, and the prompt."""
    if state != WAITING or not output or output.endswith("\n"):
        return output, None
    cut = output.rfind("\n") + 1
    return output[:cut], output[cut:]


def clean_repl_output(body: str, prompt: str | None) -> str:
    """Remove the Python prompts (">>> ", "... ") that a REPL prints before each line of a statement."""
    if prompt is None or not _PYTHON_PROMPT.match(prompt):
        return body
    return _PYTHON_PROMPTS_AT_LINE_START.sub("", body)


def fit_lines(text: str, room: int) -> tuple[str, int | None]:
    """text when it fits in room characters, with None. Otherwise the longest run of whole lines that
    fits and how many lines that is; a first line longer than room is cut (0 whole lines)."""
    if len(text) <= room:
        return text, None
    cut = text.rfind("\n", 0, room)
    if cut < 0:
        return text[:room], 0
    return text[: cut + 1], text.count("\n", 0, cut + 1)


def with_newline(text: str) -> str:
    return text if text.endswith("\n") else text + "\n"


def status_line(res: ProcResult, prompt: str | None, state: str) -> str:
    if state == EXITED:
        return f"[Process {res.pid} finished with exit code {res.exit_code} after {format_duration(res.runtime_ms)}.]"
    if state == WAITING:
        shown = f' (prompt "{prompt.strip()}")' if prompt and prompt.strip() else ""
        return f"[Process {res.pid} is waiting for input{shown}. Send input with interact_with_process.]"
    return (
        f"[Process {res.pid} is still running ({format_duration(res.runtime_ms)} so far). "
        "Read new output with read_process_output, or stop it with force_terminate.]"
    )


def timing_line(res: ProcResult, timing: Timing, state: str) -> str:
    reason = EXIT_REASONS.get(state, "timeout")
    return (
        f"Timing: exit reason: {reason}; call {timing.call_ms} ms; wait limit: {timing.wait_ms} ms; "
        f"process runtime {res.runtime_ms} ms"
    )


def cut_note(res: ProcResult, kept_lines: int) -> str:
    following = res.start_line + kept_lines
    return f"[Output cut at the response limit: call read_process_output(pid={res.pid}, offset={following}) for the rest.]"


def long_line_note(res: ProcResult, line_chars: int, shown_chars: int) -> str:
    """A first line longer than the room: what was shown, that the rest of the line cannot be paged to,
    and where the next line starts."""
    line = res.start_line
    following = (
        f" The next line is at read_process_output(pid={res.pid}, offset={line + 1})."
        if res.total_lines > line + 1
        else ""
    )
    return (
        f"[Line {line} has {line_chars:,} characters; only the first {shown_chars:,} fit in this response, and "
        "read_process_output cannot return the rest of a line. To read all of it, run the command again with "
        "its output redirected to a file and read the file in pieces (for example "
        f"start_process(\"fold -w 1000 FILE\") and read_process_output).{following}]"
    )


BUFFER_SIZE = "8 MiB"
"""How much output the agent keeps per session; older output is dropped."""


def dropped_note(res: ProcResult) -> str:
    """The line that names the lines a read asked for and the agent's buffer no longer keeps, or ""."""
    if res.dropped_from is None or res.dropped_from >= res.start_line:
        return ""
    last = res.start_line - 1
    lines = f"Line {last} is" if res.dropped_from == last else f"Lines {res.dropped_from} to {last} are"
    return f"[{lines} no longer kept; the output buffer holds the last {BUFFER_SIZE}.]\n"


def waiting_note(res: ProcResult) -> str:
    if not res.remaining:
        return ""
    return f"[{res.remaining} more lines are waiting: read them with read_process_output(pid={res.pid}).]"


def range_note(res: ProcResult) -> str:
    if not res.remaining:
        return ""
    following = res.start_line + res.lines_read
    return f"[{res.remaining} more lines after these: call read_process_output(pid={res.pid}, offset={following}).]"


@dataclass(frozen=True)
class Shown:
    """What one reply shows: the output (prompt removed), the prompt and the state to report."""

    body: str
    prompt: str | None
    state: str
    empty: str
    more: str


def cut_or_long_line_note(res: ProcResult, body: str, kept: str, kept_lines: int) -> str:
    if kept_lines > 0:
        return cut_note(res, kept_lines)
    return long_line_note(res, len(body.split("\n", 1)[0]), len(kept))


def finish(res: ProcResult, shown: Shown, timing: Timing | None, room: int) -> str:
    """The lines the buffer dropped, if any, then the output, cut to room with a note naming the offset
    to continue from, then the status line and, when asked for, the timing line."""
    kept, cut = fit_lines(shown.body, room)
    parts = [dropped_note(res)]
    parts += [with_newline(kept)] if kept else ([shown.empty + "\n"] if shown.empty else [])
    note = shown.more if cut is None else cut_or_long_line_note(res, shown.body, kept, cut)
    if note:
        parts.append(note + "\n")
    parts.append(status_line(res, shown.prompt, shown.state))
    if timing is not None:
        parts.append("\n" + timing_line(res, timing, shown.state))
    return "".join(parts)


def render_start(device_id: str, res: ProcResult, timing: Timing | None, room: int) -> str:
    body, prompt = split_prompt(res.output, res.state)
    head = f'Process started with PID {res.pid} on device "{device_id}".\nInitial output:\n'
    shown = Shown(body, prompt, res.state, "(no output yet)", waiting_note(res))
    return head + finish(res, shown, timing, room)


def quiet_after_input(res: ProcResult) -> bool:
    """No output at all after an input while the agent says "waiting": the prompt it sees is the one
    from before the input, so the REPL is still working."""
    return res.state == WAITING and not res.output


def interact_state(res: ProcResult) -> str:
    return RUNNING if quiet_after_input(res) else res.state


def render_interact(res: ProcResult, timing: Timing | None, room: int) -> str:
    state = interact_state(res)
    body, prompt = split_prompt(res.output, state)
    shown = Shown(clean_repl_output(body, prompt), prompt, state, "(no output)", waiting_note(res))
    return finish(res, shown, timing, room)


def read_header(res: ProcResult, offset: int) -> str:
    counts = f"(total: {res.total_lines} lines, {res.remaining} remaining)"
    if offset == 0 and res.lines_read == 0:
        return f"[No new output (total: {res.total_lines} lines)]"
    if offset == 0:
        return f"[Reading {res.lines_read} new lines from line {res.start_line} {counts}]"
    which = f"{res.lines_read} lines" if offset > 0 else f"last {res.lines_read} lines"
    return f"[Reading {which} from line {res.start_line} {counts}]"


def render_read(res: ProcResult, offset: int, timing: Timing | None, room: int) -> str:
    _, prompt = split_prompt(res.output, res.state)
    more = waiting_note(res) if offset == 0 else range_note(res)
    shown = Shown(res.output, prompt, res.state, "", more)
    return read_header(res, offset) + "\n" + finish(res, shown, timing, room)


def render_terminate(res: ProcResult) -> str:
    if res.state == EXITED:
        return f"Process {res.pid} terminated (exit code {res.exit_code})."
    return f"Process {res.pid} is still running after SIGTERM and SIGKILL; check it with list_sessions."


def render_exited_input(device_id: str, res: ProcResult) -> str:
    tail = f" Its last output:\n{res.output}" if res.output else ""
    return (
        f'Process {res.pid} on device "{device_id}" has already exited (exit code {res.exit_code}); '
        f"the input was not sent.{tail}"
    )


def session_line(session: Mapping[str, Any]) -> str:
    state = session.get("state", "")
    if state == EXITED:
        state = f"exited (code {session.get('exitCode')})"
    blocked = "true" if session.get("blocked") else "false"
    runtime = format_duration(int(session.get("runtimeMs", 0)))
    return f"PID: {session.get('pid')}, Blocked: {blocked}, State: {state}, Runtime: {runtime}, Command: {session.get('command')}"


def ended_handles(handles: Iterable[ProcessHandle], boot_id: str, live_pids: set[int]) -> list[ProcessHandle]:
    """The recorded handles whose session the agent no longer has (another boot, or cleaned up)."""
    return [h for h in handles if h.boot_id != boot_id or h.pid not in live_pids]


def ended_line(handle: ProcessHandle) -> str:
    return f"PID {handle.pid} ({handle.program})" if handle.program else f"PID {handle.pid}"


def render_sessions(device_id: str, sessions: Sequence[Mapping[str, Any]], ended: Sequence[ProcessHandle]) -> str:
    if not sessions and not ended:
        return f'No sessions on device "{device_id}".'
    lines = [f'Sessions on device "{device_id}":', *(session_line(s) for s in sessions)]
    if ended:
        gone = ", ".join(ended_line(h) for h in ended)
        lines.append(f"Ended since the hub started them (the agent restarted or cleaned them up): {gone}")
    return "\n".join(lines)


PROCESS_COLUMNS = f"{'PID':>7} {'PPID':>7} {'USER':<12} {'CPU%':>5} {'MEM%':>5} {'RSS_KB':>9} COMMAND"


def process_line(row: Mapping[str, Any], session_pids: set[int]) -> str:
    mark = " [session]" if row.get("pid") in session_pids else ""
    return (
        f"{row.get('pid', ''):>7} {row.get('ppid', ''):>7} {row.get('user', ''):<12} "
        f"{float(row.get('cpu', 0)):>5.1f} {float(row.get('mem', 0)):>5.1f} {row.get('rssKb', 0):>9} "
        f"{row.get('command', '')}{mark}"
    )


def render_processes(device_id: str, rows: Sequence[Mapping[str, Any]], session_pids: set[int]) -> str:
    lines = [f'Processes on device "{device_id}" ({len(rows)}):', PROCESS_COLUMNS]
    lines.extend(process_line(row, session_pids) for row in rows)
    return "\n".join(lines)


def render_kill(device_id: str, pid: int, reply: Mapping[str, Any]) -> str:
    where = f'on device "{device_id}"'
    if reply.get("session"):
        return (
            f"Killed process session {pid} {where} and its process group. "
            "Its final output stays readable with read_process_output."
        )
    others = [p for p in reply.get("killed") or [] if p != pid]
    if not others:
        return f"Killed process {pid} {where}."
    noun = "descendant" if len(others) == 1 else "descendants"
    return f"Killed process {pid} {where} and {len(others)} {noun} ({', '.join(map(str, others))})."
