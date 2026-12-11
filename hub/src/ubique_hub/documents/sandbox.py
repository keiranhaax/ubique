"""run_job: run one converter on some bytes in a fresh, locked-down worker process.

    converted = await run_job("<module>.<function>", {"doc.pdf": data}, {"pages": [1, 2]}, call.budget)

1. Check the converter name, the input names and sizes and that params are JSON (no process yet).
2. Take a job slot: at most Limits.max_jobs workers run at once. A job that cannot get one before its
   deadline fails with SandboxBusy.
3. Run the job as its own task, which holds the slot until the job has ended and been cleaned up:
   a. make a job directory (sandbox_job) and write the request and inputs to it from a thread;
   b. start the worker (sandbox_process): this interpreter, a clean environment, its own process group,
      killed at the deadline (the call's remaining time minus Limits.reserve_s), its result capped;
   c. remove the job directory, always: after success, failure, timeout and cancellation.
4. Turn the result frame into a Converted, or into the matching error (types.py).

Every wait on the way is bounded: the slot, the inputs and the worker by the deadline, the reap after
the kill by sandbox_process.REAP_S, the clean-up by CLEANUP_S. If the caller is cancelled, the job is
stopped (its worker killed at once) and cleaned up before the cancellation goes on; if the caller is
cancelled again meanwhile (anyio cancels repeatedly), the job finishes its clean-up on its own.

The worker locks itself down (lockdown.py) before it reads anything; if it cannot, the job fails with
SandboxUnavailable. Nothing ever converts outside the sandbox, and nothing turns it off.
"""

import asyncio
import functools
import logging
import math
import signal
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ubique_hub.budget import Budget
from ubique_hub.documents import sandbox_job, sandbox_process, sandbox_protocol
from ubique_hub.documents.sandbox_process import Finished
from ubique_hub.documents.sandbox_protocol import ProtocolError
from ubique_hub.documents.types import (
    ConversionError,
    Converted,
    ConverterFailed,
    SandboxBusy,
    SandboxCrashed,
    SandboxError,
    SandboxLimit,
    SandboxTimeout,
    SandboxUnavailable,
)

log = logging.getLogger(__name__)

MiB = 1 << 20
HEADER_SLACK = 64 << 10
"""Room for the result header on top of Limits.output_bytes."""
SLOT_POLL_S = 0.05
CLEANUP_S = 2.0
"""How long the hub waits after a job for the thread writing its inputs to finish, and then for the
removal of its job directory. Past either it logs and goes on (the removal thread finishes on its own)."""
END_S = sandbox_process.REAP_S + 2 * CLEANUP_S
"""The longest a job takes to end once stopped: the reap, then the clean-up."""
MAX_LOGGED = 300
"""Characters of each piece of worker text the hub logs (a traceback frame, a reason)."""


@dataclass(frozen=True)
class Limits:
    max_jobs: int = 2
    """Workers at once. The hub unit's MemoryMax (hub/deploy/ubique-hub.service) covers the hub and all its
    workers, each limited to memory_bytes of address space."""
    input_bytes: int = 64 * MiB
    """All inputs of one job together."""
    output_bytes: int = 32 * MiB
    """Converted.data (as JSON) and Converted.files together. The agent takes at most 64 MiB per request,
    and a file written back travels as base64 (4/3 larger)."""
    memory_bytes: int = 768 * MiB
    """RLIMIT_AS of a worker: its address space, not only what it touches. WeasyPrint and pdfium peak at
    about 300 MiB of address space (130 MiB resident) on a small document."""
    file_bytes: int = 256 * MiB
    """RLIMIT_FSIZE: the largest file a worker may write in its job directory."""
    open_files: int = 256
    stderr_bytes: int = 8 << 10
    reserve_s: float = 1.0
    """Call time kept back for the caller after the job (writing the result to the device, the reply)."""


LIMITS = Limits()


class JobSlots:
    """A process-wide count of running workers, usable from any event loop."""

    def __init__(self, size: int):
        self.size = size
        self._used = 0
        self._lock = threading.Lock()

    def try_take(self) -> bool:
        with self._lock:
            if self._used >= self.size:
                return False
            self._used += 1
            return True

    def give_back(self) -> None:
        with self._lock:
            self._used -= 1

    @property
    def in_use(self) -> int:
        with self._lock:
            return self._used

    async def take(self, deadline: float, clock: Callable[[], float] = time.monotonic) -> bool:
        """Wait for a slot until deadline (on clock); False if none came free."""
        while not self.try_take():
            left = deadline - clock()
            if left <= 0:
                return False
            await asyncio.sleep(min(SLOT_POLL_S, left))
        return True


SLOTS = JobSlots(LIMITS.max_jobs)
JOBS: "set[asyncio.Task[Finished]]" = set()
"""Jobs not yet ended and cleaned up. Holds them, so a job whose caller has gone still finishes."""


@dataclass(frozen=True)
class Job:
    converter: str
    wall_time_s: float
    limits: Limits


async def run_job(converter: str, inputs: Mapping[str, bytes], params: Mapping[str, Any], budget: Budget) -> Converted:
    """Run converter ("<module>.<function>" in ubique_hub.documents) on inputs in a fresh sandbox worker.
    Raises ConversionError (the converter's own message) or a SandboxError for Claude; ValueError for a
    bad converter name, input name or params (a hub bug)."""
    return await run_sandboxed(converter, inputs, params, budget)


async def run_sandboxed(
    converter: str,
    inputs: Mapping[str, bytes],
    params: Mapping[str, Any],
    budget: Budget,
    *,
    limits: Limits | None = None,
    fail_at: str = "",
) -> Converted:
    """run_job with explicit limits, and fail_at for tests: a lockdown step that fails on purpose."""
    limits = limits or LIMITS
    request = prepare(converter, inputs, params, limits)
    deadline = time.monotonic() + budget.remaining_s() - limits.reserve_s
    if deadline <= time.monotonic():
        raise budget.exceeded()
    slots = SLOTS
    if not await slots.take(deadline):
        raise SandboxBusy(BUSY)
    stop: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    job = start_job(run_in_job_dir(request, inputs, limits, deadline, fail_at, stop), slots)
    finished = await follow(job, stop)
    return interpret(finished, Job(converter, budget.wall_time_s, limits))


def start_job(coroutine: Any, slots: JobSlots) -> "asyncio.Task[Finished]":
    """Run coroutine as its own task; the slot is given back when the task ends, after its clean-up."""
    task: asyncio.Task[Finished] = asyncio.ensure_future(coroutine)
    JOBS.add(task)
    task.add_done_callback(functools.partial(job_ended, slots))
    return task


def job_ended(slots: JobSlots, task: "asyncio.Task[Finished]") -> None:
    JOBS.discard(task)
    slots.give_back()


async def follow(job: "asyncio.Task[Finished]", stop: "asyncio.Future[None]") -> Finished:
    """The job's result. When the caller is cancelled: stop the job, wait (at most END_S) until it has
    ended and been cleaned up, then let the cancellation go on."""
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        if not stop.done():
            stop.set_result(None)
        await asyncio.wait([job], timeout=END_S)
        raise


def prepare(converter: str, inputs: Mapping[str, bytes], params: Mapping[str, Any], limits: Limits) -> bytes:
    """The request file's bytes, after checking everything that needs no process."""
    sandbox_protocol.split_converter(converter)
    bad = [n for n, data in inputs.items() if not sandbox_protocol.is_plain_name(n) or not isinstance(data, bytes)]
    if bad:
        raise ValueError("input names must be plain names ([A-Za-z0-9._-], at most 64) and values bytes")
    total = sum(len(data) for data in inputs.values())
    if total > limits.input_bytes:
        raise SandboxLimit(input_too_large(total, limits))
    return sandbox_protocol.encode_request(converter, params, list(inputs))


async def run_in_job_dir(
    request: bytes, inputs: Mapping[str, bytes], limits: Limits, deadline: float, fail_at: str, stop: "asyncio.Future[None]"
) -> Finished:
    job_dir = sandbox_job.make_dir()
    filling = asyncio.ensure_future(asyncio.to_thread(sandbox_job.fill, job_dir, request, inputs))
    try:
        ready, _ = await asyncio.wait([filling, stop], timeout=max(0.0, deadline - time.monotonic()), return_when=asyncio.FIRST_COMPLETED)
        if filling not in ready:
            return Finished(None, b"", b"", timed_out=not stop.done(), stopped=stop.done())
        filling.result()
        timeout = max(0.0, deadline - time.monotonic())
        argv = sandbox_job.command(
            job_dir,
            cpu_s=math.ceil(timeout) + 1,
            memory_bytes=limits.memory_bytes,
            file_bytes=limits.file_bytes,
            open_files=limits.open_files,
            fail_at=fail_at,
        )
        return await sandbox_process.run(
            argv,
            cwd=job_dir,
            env=sandbox_job.environment(job_dir),
            timeout_s=timeout,
            output_cap=limits.output_bytes + HEADER_SLACK,
            stderr_cap=limits.stderr_bytes,
            stop=stop,
        )
    finally:
        await clean_up(filling, job_dir)


async def clean_up(filling: "asyncio.Future[None]", job_dir: str) -> None:
    """Remove the job directory once the thread writing the inputs is done with it. Each wait is bounded
    by CLEANUP_S; a cancellation while waiting for that thread still starts the removal."""
    try:
        await asyncio.wait([filling], timeout=CLEANUP_S)
    finally:
        removal = asyncio.ensure_future(asyncio.to_thread(sandbox_job.remove, job_dir))
        done, _ = await asyncio.wait([removal], timeout=CLEANUP_S)
        if not done:
            log.warning("document job directory %s: still being removed after %g s", job_dir, CLEANUP_S)


def interpret(finished: Finished, job: Job) -> Converted:
    try:
        return outcome(finished, job)
    except SandboxError as e:
        e.worker_stderr = finished.stderr_tail
        raise


def outcome(finished: Finished, job: Job) -> Converted:
    if finished.timed_out:
        log.info("document job %s: stopped at the deadline", job.converter)
        raise SandboxTimeout(timed_out(job.wall_time_s))
    if finished.overflow:
        log.info("document job %s: result over %d bytes", job.converter, job.limits.output_bytes)
        raise SandboxLimit(output_too_large(job.limits))
    try:
        header, files = sandbox_protocol.decode_frame(finished.stdout)
    except ProtocolError as e:
        raise died(finished.returncode, job, str(e)) from None
    status = header["status"]
    if finished.returncode != sandbox_protocol.exit_code(status):
        raise died(finished.returncode, job, f"its result came with exit status {finished.returncode}")
    if status == "ok":
        return Converted(header.get("data"), files)
    raise failed(header, job)


def failed(header: Mapping[str, Any], job: Job) -> Exception:
    """The exception for a worker's non-ok status."""
    status = header["status"]
    handler = FAILURES.get(status)
    if handler is None:
        log.error("document job %s: unknown worker status %s", job.converter, printable(status, 40))
        return SandboxCrashed(NO_RESULT)
    return handler(header, job)


def printable(text: str, limit: int = MAX_LOGGED, keep: str = "") -> str:
    """Worker text cut to limit characters, with every unprintable character but those in keep written as
    its Python escape (a newline, an ESC, a line separator): without keep, one printable line for the log."""
    return "".join(ch if ch.isprintable() or ch in keep else escaped(ch) for ch in text[:limit])[:limit]


def escaped(ch: str) -> str:
    return ch.encode("unicode_escape").decode("ascii")


def conversion_error(header: Mapping[str, Any], job: Job) -> Exception:
    return ConversionError(printable(header["message"], sandbox_protocol.MAX_MESSAGE, keep="\n\t"))


def unavailable(header: Mapping[str, Any], job: Job) -> Exception:
    step, reason = printable(header["step"], 40), printable(header["reason"])
    log.error("document sandbox not available: lockdown step %s failed: %s", step, reason)
    return SandboxUnavailable(
        f"Documents cannot be converted on this hub: the document sandbox is not available "
        f"(lockdown step {step}: {reason}). Nothing was converted; the hub never converts a document "
        "outside its sandbox."
    )


def converter_failed(header: Mapping[str, Any], job: Job) -> Exception:
    frames = [printable(f) for f in header["frames"][-sandbox_protocol.MAX_FRAMES :]]
    log.error("document converter %s failed: %s; at %s", job.converter, printable(header["error"]), " < ".join(reversed(frames)))
    return ConverterFailed(CONVERTER_FAILED)


def bad_converter(header: Mapping[str, Any], job: Job) -> Exception:
    return ValueError(f"the sandbox worker refused converter {job.converter!r}: {printable(header['message'])}")


def memory(header: Mapping[str, Any], job: Job) -> Exception:
    return SandboxLimit(
        f"Converting this document needs more memory than the hub's document sandbox allows "
        f"({job.limits.memory_bytes // MiB} MiB). Ask for a smaller part of it, or use a smaller file."
    )


def file_size(header: Mapping[str, Any], job: Job) -> Exception:
    return SandboxLimit(
        f"The conversion tried to write a file larger than the document sandbox allows "
        f"({job.limits.file_bytes // MiB} MiB). Ask for a smaller part of the document."
    )


FAILURES: dict[str, Callable[[Mapping[str, Any], Job], Exception]] = {
    "conversion_error": conversion_error,
    "unavailable": unavailable,
    "converter_failed": converter_failed,
    "bad_converter": bad_converter,
    "memory": memory,
    "file_size": file_size,
}


def died(returncode: int | None, job: Job, problem: str) -> SandboxError:
    """The error for a worker that sent no usable result (problem says why, in the hub's own words)."""
    if returncode is not None and returncode < 0:
        return signalled(-returncode, job)
    log.error("document job %s: the worker ended (exit %s) without a usable result: %s", job.converter, returncode, problem)
    return SandboxCrashed(NO_RESULT)


def signalled(number: int, job: Job) -> SandboxError:
    name = signal_name(number)
    log.warning("document job %s: the worker died from %s", job.converter, name)
    if number == signal.SIGSYS:
        return SandboxCrashed(FORBIDDEN)
    if number in (signal.SIGKILL, signal.SIGXCPU):
        return SandboxCrashed(KILLED.format(memory=job.limits.memory_bytes // MiB))
    return SandboxCrashed(CRASHED.format(signal=name, memory=job.limits.memory_bytes // MiB))


def signal_name(number: int) -> str:
    try:
        return signal.Signals(number).name
    except ValueError:
        return f"signal {number}"


def timed_out(wall_time_s: float) -> str:
    return (
        f"The document took too long to convert: the hub stopped the conversion when this call's "
        f"{wall_time_s:g} s time budget ran out. Ask for less at once (fewer pages, a smaller range) or "
        "use a smaller file."
    )


def input_too_large(total: int, limits: Limits) -> str:
    return (
        f"The document is too large for the hub to convert: {total / MiB:.1f} MiB of input, and the limit "
        f"is {limits.input_bytes // MiB} MiB per conversion."
    )


def output_too_large(limits: Limits) -> str:
    return (
        f"The converted result is too large: the conversion produced more than "
        f"{limits.output_bytes // MiB} MiB, the hub's limit. Ask for a smaller part of the document."
    )


BUSY = "The hub is busy converting other documents and could not start this one in time. Try again in a moment."
CONVERTER_FAILED = (
    "The document could not be converted: the hub's converter failed on it unexpectedly. "
    "The details are in the hub's log."
)
NO_RESULT = "The document converter ended unexpectedly without a result. The details are in the hub's log."
FORBIDDEN = (
    "The document converter was stopped by the hub's sandbox because it attempted a forbidden operation. "
    "The file may have been crafted to attack the converter; it was not converted."
)
KILLED = (
    "The document converter was killed for using too much CPU time or memory (the sandbox allows "
    "{memory} MiB). Ask for a smaller part of the document, or use a smaller file."
)
CRASHED = (
    "The document converter crashed ({signal}). The file may be damaged or unusual, or need more memory "
    "than the sandbox allows ({memory} MiB)."
)
