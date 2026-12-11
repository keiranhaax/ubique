"""Run one worker process: deadline, output cap, and the kill of its whole process group.

The worker starts in a new session (its own process group). The hub reads both of its pipes to their
end and never pauses them (Worker below): the result (stdout) is kept up to a cap and whatever comes
after is dropped, stderr is kept only as a bounded tail. So a hostile document cannot fill the hub's
memory, and both pipes reach their end as soon as the worker is gone. (asyncio's StreamReader pauses a
pipe it holds too much of; a paused pipe never sees its end, and Process.wait() then never returns: doc-core
request 2.)

The run ends when the worker has exited with both pipes closed, when the result goes over the cap, when
the deadline passes, or when the caller stops the job. Then the hub sends SIGKILL to the group unless the
event loop has already seen the worker exit (asyncio reaps a worker just before it reports the exit, so
the group ID cannot have been reused yet). The worker
cannot create processes or leave its group (seccomp), so nothing outlives the kill. Every wait is bounded:
the run by its deadline, the reap after the kill by REAP_S.
"""

import asyncio
import logging
import os
import signal
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

log = logging.getLogger(__name__)

REAP_S = 2.0
"""How long a killed worker may take to exit and close its pipes. Past it the hub stops waiting and
closes its ends of the pipes (logged as an error; SIGKILL cannot be ignored and the worker has no
children, so this means the kernel could not finish the kill in time)."""


@dataclass(frozen=True)
class Finished:
    returncode: int | None
    stdout: bytes
    stderr_tail: bytes
    timed_out: bool = False
    overflow: bool = False
    stopped: bool = False


class Worker(asyncio.SubprocessProtocol):
    """A worker's output as it arrives. Never pauses a pipe, so each one is read to its end."""

    def __init__(self, output_cap: int, stderr_cap: int) -> None:
        loop = asyncio.get_running_loop()
        self.output_cap = output_cap
        self.stderr_cap = stderr_cap
        self.output = bytearray()
        self.tail = b""
        self.overflow: asyncio.Future[None] = loop.create_future()
        """Done once the result went over output_cap (the result kept so far is dropped)."""
        self.closed: asyncio.Future[None] = loop.create_future()
        """Done once the worker has exited and both its pipes are closed."""

    def pipe_data_received(self, fd: int, data: bytes) -> None:
        if fd == 1:
            self.add_output(data)
        else:
            self.tail = (self.tail + data)[-self.stderr_cap :]

    def add_output(self, data: bytes) -> None:
        if self.overflow.done():
            return
        self.output += data
        if len(self.output) > self.output_cap:
            self.output = bytearray()
            self.overflow.set_result(None)

    def connection_lost(self, exc: Exception | None) -> None:
        self.closed.set_result(None)


async def run(
    argv: Sequence[str],
    *,
    cwd: str,
    env: Mapping[str, str],
    timeout_s: float,
    output_cap: int,
    stderr_cap: int,
    stop: "asyncio.Future[None] | None" = None,
) -> Finished:
    """Run argv until it ends, its result passes output_cap, timeout_s passes or stop is done; then kill
    its process group and wait (at most REAP_S) until it is reaped and its pipes are closed."""
    loop = asyncio.get_running_loop()
    transport, worker = await loop.subprocess_exec(
        lambda: Worker(output_cap, stderr_cap),
        *argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        env=dict(env),
        start_new_session=True,
    )
    stop = stop or loop.create_future()
    try:
        ended, _ = await asyncio.wait([worker.closed, worker.overflow, stop], timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED)
    finally:
        kill_group(transport)
        await reap(transport, worker)
    return Finished(
        transport.get_returncode(),
        bytes(worker.output),
        worker.tail,
        timed_out=not ended,
        overflow=worker.overflow.done(),
        stopped=stop.done(),
    )


def kill_group(transport: asyncio.SubprocessTransport) -> None:
    """SIGKILL the worker's process group, only while the event loop has not seen the worker exit."""
    if transport.get_returncode() is None:
        try:
            os.killpg(transport.get_pid(), signal.SIGKILL)
        except ProcessLookupError:
            pass


async def reap(transport: asyncio.SubprocessTransport, worker: Worker) -> None:
    """Wait until the killed worker has exited and its pipes are closed (at most REAP_S), then close the
    transport. The transport is closed even if the wait is cancelled."""
    try:
        done, _ = await asyncio.wait([worker.closed], timeout=REAP_S)
        if not done:
            log.error("document worker %d had not ended %g s after SIGKILL; closing its pipes", transport.get_pid(), REAP_S)
    finally:
        transport.close()
