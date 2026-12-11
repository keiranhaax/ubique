"""Routing for the session tools: which device a PID or search sessionId goes to, and what happens when
the session is gone.

A call that names deviceId goes to that device. Without deviceId, a handle the hub recorded (see
proc_handles) picks its device; otherwise Desktop Commander's rule applies (only one device online).
These tools are registered as hub tools (on_device=False) so that the handle map is consulted before the
device is resolved; the chosen device is reported with ToolCall.route_to, so the audit names it.

Process calls carry the boot ID recorded with the handle. When the agent answers `agent_restarted`,
Claude is told that the session ended because the agent restarted, and the handle is kept, marked ended,
so every later call on that PID gets the same answer (see proc_handles). kill_process carries no boot
ID, so check_boot first confirms that a recorded PID is still a running session of the same boot.
Search calls carry no boot ID; when a known search is missing, the device's health is checked again and
a new boot ID means the same thing.
"""

import math
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from ubique_hub.agent_client import AgentClient, JSONObject
from ubique_hub.devices import Device
from ubique_hub.errors import AgentRestarted, HubError, NoSession, ToolInputError
from ubique_hub.pipeline import requested_device
from ubique_hub.proc_handles import Handles, ProcessHandle
from ubique_hub.tools import ToolCall

DEFAULT_WAIT_MS = 3000
"""Desktop Commander's wait when timeout_ms is omitted. Larger values are honoured up to the budget."""


class SessionEnded(HubError):
    """A process or search session is gone because its agent restarted."""


def process_ended(device_id: str, pid: int) -> SessionEnded:
    return SessionEnded(
        f'Process {pid} on device "{device_id}" ended because the agent restarted, and every session it '
        "had is gone. Start it again with start_process."
    )


def process_gone(device_id: str, pid: int) -> SessionEnded:
    return SessionEnded(
        f'Process {pid} on device "{device_id}" has ended and the agent no longer keeps it, so kill_process '
        f"will not signal PID {pid}: it may now belong to another process. list_sessions shows the live sessions."
    )


def process_exited(device_id: str, pid: int, exit_code: Any, outcome: str = "there is nothing to kill") -> SessionEnded:
    """kill_process or force_terminate (outcome "nothing was terminated") on a process that had exited."""
    return SessionEnded(
        f'Process {pid} on device "{device_id}" has already exited (exit code {exit_code}); {outcome}. '
        "Its output stays readable with read_process_output."
    )


def search_ended(device_id: str, session_id: str) -> SessionEnded:
    return SessionEnded(
        f'Search {session_id} on device "{device_id}" ended because the agent restarted. '
        "Start it again with start_search."
    )


# --- arguments -----------------------------------------------------------------------------------


def whole_number(name: str, value: Any) -> int:
    """value as an int; ToolInputError unless it is a whole number (the schemas say "number")."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ToolInputError(f"{name} must be a whole number, not {value!r}")
    if not float(value).is_integer():
        raise ToolInputError(f"{name} must be a whole number, not {value!r}")
    return int(value)


def positive_or(name: str, value: Any, default: int) -> int:
    """A whole number above 0, or default when value is missing or not above 0."""
    number = default if value is None else whole_number(name, value)
    return number if number > 0 else default


def rounded_up(value: Any) -> Any:
    """A fractional millisecond count rounded up to a whole one; anything else unchanged."""
    if isinstance(value, float) and math.isfinite(value):
        return math.ceil(value)
    return value


def wait_ms(call: ToolCall) -> int:
    """How long the agent may wait: timeout_ms rounded up (3000 ms when omitted), at most what the
    budget allows. Never 0, which the agent would read as "use your default"."""
    budget = call.budget
    cap_ms = int(budget.wall_time_s * 1000)
    requested = rounded_up(call.arguments.get("timeout_ms"))
    return max(1, budget.clamp_wait_ms(requested, default_ms=DEFAULT_WAIT_MS, cap_ms=cap_ms))


def line_limit(call: ToolCall) -> int:
    return int(call.hub.runtime.get("fileReadLineLimit"))


def store_of(call: ToolCall) -> Handles:
    return Handles.for_state_dir(call.hub.settings.state_dir)


# --- targets -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Target:
    device: Device
    client: AgentClient
    boot_id: str
    """The agent boot the session belongs to; "" when the hub does not know."""
    known: bool
    """The handle map has this handle for this device."""
    input_line: int | None = None
    """For a process: the output's line count at an input no output has followed yet."""


def owner(handles: Sequence[Any]) -> str | None:
    """The device that owns a handle when exactly one device has it."""
    return handles[0].device_id if len(handles) == 1 else None


async def process_target(call: ToolCall, store: Handles, pid: int) -> Target:
    """The device and boot for a PID. Ended handles count too: they still name their device and boot."""
    handles = await store.processes(pid)
    registry = call.hub.registry
    device = await registry.acquire(requested_device(call.arguments) or owner(handles))
    call.route_to(device)
    handle: ProcessHandle | None = next((h for h in handles if h.device_id == device.id), None)
    if handle is None:
        return Target(device, registry.client(device.id), registry.status(device.id).boot_id or "", False)
    return Target(device, registry.client(device.id), handle.boot_id, True, handle.input_line)


async def search_target(call: ToolCall, store: Handles, session_id: str) -> Target:
    handle = await store.search(session_id)
    registry = call.hub.registry
    device = await registry.acquire(requested_device(call.arguments) or owner([handle] if handle else []))
    call.route_to(device)
    known = handle is not None and handle.device_id == device.id
    return Target(device, registry.client(device.id), handle.boot_id if known else "", known)


# --- calls ---------------------------------------------------------------------------------------

AgentMethod = Callable[..., Awaitable[JSONObject]]


async def session_call(call: ToolCall, store: Handles, target: Target, pid: int, method: AgentMethod, **body: Any) -> JSONObject:
    """Call a /v1/proc endpoint for one session, turning a restarted agent into SessionEnded. A
    session that is gone leaves its handle marked ended, so later calls get the same answer."""
    try:
        return await method(call.budget, pid=pid, bootId=target.boot_id, **body)
    except AgentRestarted:
        await store.mark_ended(target.device.id, [pid])
        raise process_ended(target.device.id, pid) from None
    except NoSession:
        await store.mark_ended(target.device.id, [pid])
        raise


async def check_boot(call: ToolCall, store: Handles, target: Target, pid: int) -> None:
    """For kill_process, which carries no boot ID: refuse a recorded PID unless it is a running session
    of the boot it was recorded on. Another boot's PID, or one the agent has cleaned up, may now belong
    to an unrelated process; an exited session has nothing left to kill."""
    reply = await target.client.proc_sessions(call.budget)
    if reply.get("bootId") != target.boot_id:
        await store.mark_ended(target.device.id, [pid])
        raise process_ended(target.device.id, pid)
    session = next((s for s in reply.get("sessions") or [] if s.get("pid") == pid), None)
    if session is None:
        await store.mark_ended(target.device.id, [pid])
        raise process_gone(target.device.id, pid)
    if session.get("state") == "exited":
        raise process_exited(target.device.id, pid, session.get("exitCode"))


async def search_call(
    call: ToolCall, store: Handles, target: Target, session_id: str, method: AgentMethod, **body: Any
) -> JSONObject:
    """Call a /v1/search endpoint for one session. A known search that is missing because the agent
    restarted becomes SessionEnded; its handle is dropped either way."""
    try:
        return await method(call.budget, sessionId=session_id, **body)
    except NoSession:
        await store.forget_search(session_id)
        if target.known and await restarted(call, target):
            raise search_ended(target.device.id, session_id) from None
        raise


async def restarted(call: ToolCall, target: Target) -> bool:
    """Check the device's health now: has its boot ID changed since the handle was recorded? A handle
    recorded without a boot ID never counts as restarted."""
    if not target.boot_id:
        return False
    status = await call.hub.registry.check(target.device.id)
    return bool(status.boot_id) and status.boot_id != target.boot_id
