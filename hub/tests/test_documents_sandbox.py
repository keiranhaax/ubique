"""run_job through the real sandbox, as the hub calls it: results, errors, limits, deadlines, cleanup and
the fail-closed path. The converters are in ubique_hub/documents/selftest.py.

Helpers here are shared by test_documents_sandbox_escape.py and test_documents_sandbox_libraries.py.
"""

import asyncio
import contextlib
import hashlib
import json
import os
import random
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import anyio
import pytest

from ubique_hub import cli
from ubique_hub.budget import Budget
from ubique_hub.documents import lockdown, sandbox, sandbox_check, sandbox_job, sandbox_process, sandbox_protocol
from ubique_hub.documents.sandbox import JobSlots, Limits, run_job, run_sandboxed
from ubique_hub.documents.types import (
    ConversionError,
    Converted,
    ConverterFailed,
    SandboxBusy,
    SandboxCrashed,
    SandboxLimit,
    SandboxTimeout,
    SandboxUnavailable,
)
from ubique_hub.errors import BudgetExceeded

MiB = 1 << 20


def budget(seconds: float = 30.0) -> Budget:
    return Budget(seconds, 100_000, time.monotonic, time.monotonic())


def job(converter: str, inputs: Mapping[str, bytes] | None = None, params: Mapping[str, Any] | None = None,
        seconds: float = 30.0, **options: Any) -> Converted:
    return asyncio.run(run_sandboxed(converter, inputs or {}, params or {}, budget(seconds), **options))


@pytest.fixture
def jobs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The hub's temporary directory for this test, so job directories can be found and checked."""
    root = tmp_path / "jobs"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def leftovers(root: Path) -> list[str]:
    return sorted(p.name for p in root.iterdir())


def processes_mentioning(text: str) -> list[int]:
    """PIDs whose command line contains text (a job directory path)."""
    found = []
    for entry in os.listdir("/proc"):
        try:
            cmdline = Path("/proc", entry, "cmdline").read_bytes()
        except (OSError, ValueError):
            continue
        if text.encode() in cmdline and entry.isdigit():
            found.append(int(entry))
    return found


def rss_kib() -> int:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1])
    raise AssertionError("no VmRSS")


def within(seconds: float, coroutine: Any) -> Any:
    """asyncio.run(coroutine), but a run that has not ended after seconds fails instead of hanging."""
    async def guarded() -> Any:
        return await asyncio.wait_for(coroutine, seconds)

    return asyncio.run(guarded())


async def wait_until(predicate, seconds: float = 10.0) -> None:
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting"
        await asyncio.sleep(0.02)


# --- results -----------------------------------------------------------------------------------------


def test_a_job_that_does_nothing_returns_an_empty_result_and_leaves_nothing(watch):
    assert job("selftest.noop") == Converted()
    assert len(watch.workers) == 1 and watch.workers[0].get_returncode() == 0
    watch.assert_nothing_left()


def test_inputs_arrive_intact_and_outputs_return_intact(jobs_dir):
    rng = random.Random(7)
    inputs = {name: rng.randbytes(size) for name, size in
              {"empty": 0, "one.bin": 1, "doc.pdf": 65_537, "big.xlsx": 3 * MiB + 5}.items()}
    result = asyncio.run(run_job("selftest.echo", inputs, {"pages": [1, 2], "name": "é ✓"}, budget()))
    assert result.files == inputs
    assert result.data["sha256"] == {n: hashlib.sha256(d).hexdigest() for n, d in inputs.items()}
    assert result.data["params"] == {"pages": [1, 2], "name": "é ✓"}
    assert Path(result.data["cwd"]).parent == jobs_dir
    assert leftovers(jobs_dir) == []


def test_two_jobs_at_once_each_get_their_own_directory_and_data(jobs_dir):
    async def both():
        return await asyncio.gather(
            run_job("selftest.echo", {"a": b"first"}, {"n": 1}, budget()),
            run_job("selftest.echo", {"a": b"second"}, {"n": 2}, budget()),
        )

    first, second = asyncio.run(both())
    assert (first.files, first.data["params"]) == ({"a": b"first"}, {"n": 1})
    assert (second.files, second.data["params"]) == ({"a": b"second"}, {"n": 2})
    assert first.data["cwd"] != second.data["cwd"]
    assert leftovers(jobs_dir) == []


def test_the_worker_starts_clean_in_its_own_group_with_its_limits(jobs_dir, tmp_path, monkeypatch):
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", "/run/credentials/ubique-hub.service")
    monkeypatch.setenv("STATE_DIRECTORY", "/var/lib/ubique-hub")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    leaked = os.open(tmp_path / "hub-file", os.O_CREAT | os.O_RDWR)
    os.set_inheritable(leaked, True)
    try:
        facts = job("selftest.identity", seconds=10.0).data
    finally:
        os.close(leaked)
    cwd = facts["cwd"]
    assert Path(cwd).parent == jobs_dir and facts["env"]["HOME"] == cwd and facts["env"]["TMPDIR"] == f"{cwd}/tmp"
    assert set(facts["env"]) == {"PATH", "HOME", "TMPDIR", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "LANG",
                                 "LC_ALL", "TZ", "MALLOC_ARENA_MAX"}
    assert facts["ppid"] == os.getpid() and facts["pgid"] == facts["pid"] == facts["sid"]
    assert facts["fds"] == [0, 1, 2, 3], "stdin, stdout and stderr, and the result pipe"
    limits = Limits()
    assert facts["limits"]["RLIMIT_AS"] == [limits.memory_bytes] * 2
    assert facts["limits"]["RLIMIT_FSIZE"] == [limits.file_bytes] * 2
    assert facts["limits"]["RLIMIT_NOFILE"] == [limits.open_files] * 2
    assert facts["limits"]["RLIMIT_CORE"] == [0, 0]
    assert facts["limits"]["RLIMIT_CPU"][0] == facts["limits"]["RLIMIT_CPU"][1] <= 11


# --- errors ------------------------------------------------------------------------------------------


def test_a_conversion_error_message_passes_through_unchanged(jobs_dir):
    message = "Sheet 'Q3' does not exist. Sheets: Q1, Q2."
    with pytest.raises(ConversionError) as caught:
        job("selftest.refuse", params={"message": message})
    assert str(caught.value) == message
    assert leftovers(jobs_dir) == []


def test_any_other_converter_exception_gets_one_fixed_message_and_a_logged_trace(jobs_dir, caplog):
    with pytest.raises(ConverterFailed) as caught:
        job("selftest.break_down", params={"message": "CONFIDENTIAL-DOCUMENT-TEXT"})
    assert str(caught.value) == sandbox.CONVERTER_FAILED
    assert "ValueError" in caplog.text and "selftest.py" in caplog.text and "in break_down" in caplog.text
    assert "CONFIDENTIAL-DOCUMENT-TEXT" not in caplog.text
    assert leftovers(jobs_dir) == []


def test_a_result_that_is_not_converted_is_a_converter_failure(jobs_dir, caplog):
    with pytest.raises(ConverterFailed):
        job("selftest.wrong_result", params={"value": "a string"})
    assert "BadResult" in caplog.text


@pytest.mark.parametrize("name", ["sandbox.run_job", "worker.main", "lockdown.apply", "types.Converted",
                                  "selftest", "selftest._private", "selftest.echo.x"])
def test_names_that_are_not_converters_are_refused_before_a_job_starts(jobs_dir, name):
    with pytest.raises(ValueError, match="not a converter name"):
        job(name)
    assert leftovers(jobs_dir) == []


@pytest.mark.parametrize("name", ["selftest.no_such_function", "selftest.ConversionError", "selftest.socket",
                                  "no_such_module.convert", "os.system"])
def test_the_worker_refuses_names_that_are_not_functions_defined_in_their_module(jobs_dir, name):
    with pytest.raises(ValueError, match="refused converter"):
        job(name)
    assert leftovers(jobs_dir) == []


def test_bad_input_names_and_params_are_hub_bugs(jobs_dir):
    with pytest.raises(ValueError):
        job("selftest.echo", {"../escape": b"x"})
    with pytest.raises(ValueError):
        job("selftest.echo", params={"x": object()})
    assert leftovers(jobs_dir) == []


# --- limits ------------------------------------------------------------------------------------------


def test_input_over_the_limit_fails_before_a_job_starts(jobs_dir):
    with pytest.raises(SandboxLimit, match="too large for the hub to convert"):
        job("selftest.echo", {"a": b"x" * 2048}, limits=Limits(input_bytes=1024))
    assert leftovers(jobs_dir) == []


@pytest.mark.parametrize("converter", ["selftest.sleep_forever", "selftest.spin_forever"])
def test_a_job_past_its_deadline_is_killed_with_its_children(jobs_dir, converter):
    started = time.monotonic()
    with pytest.raises(SandboxTimeout) as caught:
        job(converter, seconds=3.0)
    elapsed = time.monotonic() - started
    assert 1.5 < elapsed < 3.5, elapsed
    assert "took too long to convert" in str(caught.value) and "3 s" in str(caught.value)
    assert processes_mentioning(str(jobs_dir)) == []
    assert leftovers(jobs_dir) == []


# --- every way a job ends: in time, and nothing left behind ------------------------------------------


def open_pipes() -> set[str]:
    """The pipes this process holds ("pipe:[inode]")."""
    found = set()
    for fd in os.listdir("/proc/self/fd"):
        with contextlib.suppress(OSError):
            target = os.readlink(f"/proc/self/fd/{fd}")
            if target.startswith("pipe:"):
                found.add(target)
    return found


def children() -> set[int]:
    """This process's child processes, zombies included. Read again when a thread ends meanwhile (its
    children then belong to another thread of the process)."""
    for _ in range(10):
        with contextlib.suppress(FileNotFoundError):
            tasks = os.listdir("/proc/self/task")
            return {int(pid) for task in tasks for pid in Path(f"/proc/self/task/{task}/children").read_text().split()}
    raise AssertionError("threads kept ending while their children were read")


def gone(pid: int) -> bool:
    """No such process, not even a zombie."""
    return not Path(f"/proc/{pid}").exists()


BOUND_HIT = ("had not ended", "still being removed")
"""Log lines of a job that ended only because a safety bound ran out (sandbox_process.reap, sandbox.clean_up)."""


class Watch:
    """The workers a test's jobs start, and the check that a job left nothing behind."""

    def __init__(self, jobs_dir: Path, caplog: pytest.LogCaptureFixture):
        self.jobs_dir = jobs_dir
        self.caplog = caplog
        self.workers: list[asyncio.SubprocessTransport] = []
        self.pipes = open_pipes()

    def running(self) -> bool:
        return bool(self.workers) and self.workers[-1].get_returncode() is None

    def assert_nothing_left(self) -> None:
        assert not [r for r in self.caplog.records if any(text in r.getMessage() for text in BOUND_HIT)]
        assert leftovers(self.jobs_dir) == []
        assert sandbox.SLOTS.in_use == 0 and sandbox.JOBS == set()
        assert open_pipes() <= self.pipes
        for worker in self.workers:
            pid = worker.get_pid()
            assert worker.is_closing() and worker.get_returncode() is not None
            assert pid not in children()
            with pytest.raises(ProcessLookupError):
                os.killpg(pid, 0)


@pytest.fixture
def watch(jobs_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> Watch:
    watched = Watch(jobs_dir, caplog)

    class Recorded(sandbox_process.Worker):
        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            watched.workers.append(transport)  # type: ignore[arg-type]
            super().connection_made(transport)

    monkeypatch.setattr(sandbox_process, "Worker", Recorded)
    return watched


def end_of(call: Callable[[], Any], seconds: float) -> tuple[Any, float]:
    """Run call() in a fresh event loop: (its result or the exception it raised, seconds it took). A run
    longer than seconds + 5 fails instead of hanging; no task may be left in the loop."""
    async def run() -> tuple[Any, float]:
        started = time.monotonic()
        try:
            outcome = await asyncio.wait_for(call(), seconds + 5)
        except Exception as e:
            outcome = e
        elapsed = time.monotonic() - started
        assert asyncio.all_tasks() == {asyncio.current_task()}
        return outcome, elapsed

    return asyncio.run(run())


ENDINGS = {
    "success": ("selftest.echo", {"a": b"x"}, {}, 30.0, {}, Converted),
    "conversion error": ("selftest.refuse", {}, {"message": "not a PDF"}, 30.0, {}, ConversionError),
    "converter failure": ("selftest.break_down", {}, {"message": "oops"}, 30.0, {}, ConverterFailed),
    "crash": ("selftest.segfault", {}, {}, 30.0, {}, SandboxCrashed),
    "forbidden call": ("selftest.forbidden_call", {}, {}, 30.0, {}, SandboxCrashed),
    "memory": ("selftest.allocate", {}, {"bytes": 4 << 30}, 30.0, {}, SandboxLimit),
    "result over the cap": ("selftest.big_output", {}, {"bytes": 200 * MiB}, 30.0, {}, SandboxLimit),
    "result over the cap, still in a wide pipe": (
        "selftest.big_output", {}, {"bytes": 64 * MiB, "pipe_bytes": MiB}, 30.0, {"limits": Limits(output_bytes=MiB)},
        SandboxLimit),
    "stderr flood": ("selftest.noisy", {}, {"bytes": 64 * MiB}, 30.0, {}, Converted),
    "stderr flood until the deadline": ("selftest.noisy_forever", {}, {}, 3.0, {}, SandboxTimeout),
    "deadline while sleeping": ("selftest.sleep_forever", {}, {}, 3.0, {}, SandboxTimeout),
    "deadline while spinning": ("selftest.spin_forever", {}, {}, 3.0, {}, SandboxTimeout),
    "lockdown fails": ("selftest.noop", {}, {}, 30.0, {"fail_at": "seccomp"}, SandboxUnavailable),
}


@pytest.mark.parametrize("ending", ENDINGS)
def test_every_way_a_job_ends_returns_in_time_and_leaves_nothing(watch, ending):
    converter, inputs, params, seconds, options, expected = ENDINGS[ending]
    outcome, elapsed = end_of(lambda: run_sandboxed(converter, inputs, params, budget(seconds), **options), seconds)
    assert isinstance(outcome, expected), outcome
    assert elapsed < seconds, elapsed
    assert len(watch.workers) == 1
    watch.assert_nothing_left()


def test_the_deadline_passing_while_the_inputs_are_written_ends_the_job_in_time(watch, monkeypatch):
    fill = sandbox_job.fill

    def slow_fill(*args: Any) -> None:
        time.sleep(1.5)
        fill(*args)

    monkeypatch.setattr(sandbox_job, "fill", slow_fill)
    outcome, elapsed = end_of(lambda: run_job("selftest.noop", {"a": b"x"}, {}, budget(2.0)), 2.0)
    assert isinstance(outcome, SandboxTimeout), outcome
    assert elapsed < 2.0 and watch.workers == []
    watch.assert_nothing_left()


def test_a_stderr_flood_is_kept_only_as_a_short_tail(watch):
    before = rss_kib()
    assert job("selftest.noisy", params={"bytes": 64 * MiB}).data == {"wrote": 64 * MiB}
    with pytest.raises(ConverterFailed) as caught:
        job("selftest.noisy", params={"bytes": MiB, "fail": True})
    assert caught.value.worker_stderr == (b"e" * MiB + b"<end>")[-sandbox.LIMITS.stderr_bytes:]
    assert rss_kib() - before < 50 * 1024
    watch.assert_nothing_left()


def test_a_cancelled_caller_gets_its_cancellation_once_the_job_is_killed_and_cleaned_up(watch):
    async def cancel_midway() -> float:
        call = asyncio.create_task(run_job("selftest.sleep_forever", {}, {}, budget()))
        await wait_until(watch.running)
        cancelled = time.monotonic()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        watch.assert_nothing_left()
        assert asyncio.all_tasks() == {asyncio.current_task()}
        return time.monotonic() - cancelled

    assert asyncio.run(cancel_midway()) < 1.0
    assert watch.workers[0].get_returncode() == -signal.SIGKILL


def test_a_caller_cancelled_before_its_job_starts_starts_no_worker(watch):
    async def cancel_at_once() -> None:
        call = asyncio.create_task(run_job("selftest.noop", {"a": b"x"}, {}, budget()))
        await asyncio.sleep(0)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        watch.assert_nothing_left()

    asyncio.run(cancel_at_once())
    assert watch.workers == []


def test_a_caller_cancelled_again_and_again_returns_at_once_and_the_job_still_cleans_up(watch):
    """anyio, which the MCP server runs handlers in, cancels a task again on every loop iteration until it
    leaves the cancelled scope: the caller cannot wait for the clean-up, so the job finishes it alone."""
    async def cancel_by_scope() -> tuple[float, float]:
        async with anyio.create_task_group() as group:
            group.start_soon(run_job, "selftest.sleep_forever", {}, {}, budget())
            await wait_until(watch.running)
            cancelled = time.monotonic()
            group.cancel_scope.cancel()
        returned = time.monotonic() - cancelled
        assert sandbox.SLOTS.in_use == 1  # held by the job until its worker is gone and its directory removed
        await wait_until(lambda: not sandbox.JOBS, sandbox.END_S)
        assert asyncio.all_tasks() == {asyncio.current_task()}
        return returned, time.monotonic() - cancelled

    returned, cleaned = asyncio.run(cancel_by_scope())
    assert returned < 0.5 and cleaned < 1.0, (returned, cleaned)
    assert watch.workers[0].get_returncode() == -signal.SIGKILL
    watch.assert_nothing_left()


def test_the_hub_stopping_during_its_startup_check_kills_the_job_and_leaves_nothing(watch):
    """At shutdown the hub's lifespan cancels the startup sandbox check and waits for it (cli.py)."""
    @contextlib.asynccontextmanager
    async def lifespan(app: Any) -> Any:
        yield

    async def serve_until_the_pdf_check_starts() -> float:
        async with cli.with_sandbox_report(lifespan)(object()):
            await wait_until(lambda: len(watch.workers) == 5, 30)  # the fifth check renders a PDF
            stopping = time.monotonic()
        stopped = time.monotonic() - stopping
        assert asyncio.all_tasks() == {asyncio.current_task()}
        return stopped

    assert asyncio.run(serve_until_the_pdf_check_starts()) < 1.0
    assert watch.workers[-1].get_returncode() == -signal.SIGKILL
    watch.assert_nothing_left()


HUB = """
import asyncio, sys, tempfile, time
tempfile.tempdir = sys.argv[1]
from ubique_hub.budget import Budget
from ubique_hub.documents import sandbox

async def serve():
    budget = Budget(30.0, 100_000, time.monotonic, time.monotonic())
    calls = [asyncio.ensure_future(sandbox.run_job("selftest.sleep_forever", {}, {}, budget)) for _ in range(3)]
    print("serving", flush=True)
    await asyncio.get_running_loop().run_in_executor(None, sys.stdin.readline)
    # returning ends asyncio.run, which cancels every task left (the calls and their jobs) and waits for them

asyncio.run(serve())
print("stopped", sandbox.SLOTS.in_use, len(sandbox.JOBS), flush=True)
"""


def start_hub(jobs_dir: Path) -> tuple[subprocess.Popen[str], list[int]]:
    """A process running three jobs (two slots) through run_job, and its two workers once they run."""
    hub = subprocess.Popen([sys.executable, "-c", HUB, str(jobs_dir)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                           text=True)
    assert hub.stdout is not None and hub.stdout.readline() == "serving\n"

    def workers() -> list[int]:
        return [pid for pid in processes_mentioning(str(jobs_dir)) if pid != hub.pid]

    asyncio.run(wait_until(lambda: len(workers()) == 2, 20))
    return hub, workers()


def test_the_hub_stopping_with_jobs_running_kills_them_and_leaves_nothing(jobs_dir):
    hub, workers = start_hub(jobs_dir)
    try:
        stopping = time.monotonic()
        out, _ = hub.communicate("stop\n", timeout=sandbox.END_S + 5)
        stopped = time.monotonic() - stopping
    finally:
        hub.kill()
    assert (out, hub.returncode) == ("stopped 0 0\n", 0)
    assert stopped < 2.0, stopped
    assert all(gone(pid) for pid in workers)
    assert leftovers(jobs_dir) == []


def test_workers_die_with_the_hub_when_it_is_killed(jobs_dir):
    """No clean-up can run then: PR_SET_PDEATHSIG kills the workers. Their job directories stay; under
    systemd they go with the unit's PrivateTmp."""
    hub, workers = start_hub(jobs_dir)
    hub.kill()
    hub.wait()
    asyncio.run(wait_until(lambda: all(gone(pid) for pid in workers), 5))


def test_a_memory_hog_fails_cleanly_and_the_hub_stays_healthy(jobs_dir):
    before = rss_kib()
    with pytest.raises(SandboxLimit, match="more memory than the hub's document sandbox allows"):
        job("selftest.allocate", params={"bytes": 4 << 30})
    assert job("selftest.allocate", params={"bytes": 64 * MiB}).data == {"allocated": 64 * MiB}
    assert rss_kib() - before < 50 * 1024
    assert job("selftest.echo", {"a": b"still fine"}).files == {"a": b"still fine"}
    assert leftovers(jobs_dir) == []


def test_a_huge_output_is_cut_off_without_filling_the_hubs_memory(jobs_dir):
    before = rss_kib()
    with pytest.raises(SandboxLimit, match="more than 32 MiB"):
        job("selftest.big_output", params={"bytes": 200 * MiB})
    assert rss_kib() - before < 100 * 1024
    with pytest.raises(SandboxLimit, match="more than 1 MiB"):
        job("selftest.echo", params={"text": "x" * (2 * MiB)}, limits=Limits(output_bytes=MiB))
    assert job("selftest.echo", {"a": b"still fine"}).files == {"a": b"still fine"}
    assert leftovers(jobs_dir) == []


def test_a_result_flood_still_in_the_pipe_at_the_cap_ends_with_the_limit_error_in_time(jobs_dir):
    """The converter widens its result pipe to 1 MiB, so most of the flood is still in flight when the
    hub stops reading at the cap. The job must still end with the limit error before its deadline, not
    wait for an end of the pipe that nobody reads (doc-core request 2)."""
    for _ in range(3):
        started = time.monotonic()
        with pytest.raises(SandboxLimit, match="more than 1 MiB"):
            within(8.0, run_sandboxed("selftest.big_output", {}, {"bytes": 64 * MiB, "pipe_bytes": MiB}, budget(5.0),
                                      limits=Limits(output_bytes=MiB)))
        assert time.monotonic() - started < 4.0
    assert leftovers(jobs_dir) == []


def test_a_file_over_the_size_limit_fails_cleanly(jobs_dir):
    with pytest.raises(SandboxLimit, match="larger than the document sandbox allows .1 MiB"):
        job("selftest.big_file", params={"bytes": 2 * MiB}, limits=Limits(file_bytes=MiB))
    assert leftovers(jobs_dir) == []


def test_a_crash_is_reported_as_a_crash(jobs_dir):
    with pytest.raises(SandboxCrashed, match="crashed .SIGSEGV."):
        job("selftest.segfault")
    assert leftovers(jobs_dir) == []


def test_a_forbidden_system_call_kills_the_worker(jobs_dir):
    with pytest.raises(SandboxCrashed, match="forbidden operation"):
        job("selftest.forbidden_call")
    assert leftovers(jobs_dir) == []


def test_the_job_directory_goes_even_when_the_worker_locked_it_up(jobs_dir):
    assert job("selftest.lock_up").data == {"locked": "EACCES", "inner": "EACCES"}, "the tree is locked, even to the worker"
    assert leftovers(jobs_dir) == []


def test_a_job_that_cannot_get_a_slot_says_the_hub_is_busy(jobs_dir, monkeypatch):
    monkeypatch.setattr(sandbox, "SLOTS", JobSlots(1))

    async def two_jobs():
        holder = asyncio.create_task(run_job("selftest.hold", {}, {"secret": "s", "wait_s": 20}, budget()))
        await wait_until(lambda: any(jobs_dir.glob("*/secret.txt")))
        with pytest.raises(SandboxBusy, match="busy"):
            await run_job("selftest.noop", {}, {}, budget(2.0))
        next(jobs_dir.glob("*/secret.txt")).with_name("release").write_text("")
        return await holder

    assert asyncio.run(two_jobs()).data["released"] is True
    assert leftovers(jobs_dir) == []


def test_a_call_with_no_time_left_starts_nothing(jobs_dir):
    spent = Budget(10.0, 100_000, time.monotonic, time.monotonic() - 9.5)
    with pytest.raises(BudgetExceeded):
        asyncio.run(run_job("selftest.noop", {}, {}, spent))
    assert leftovers(jobs_dir) == []


def test_the_event_loop_keeps_running_during_a_job(jobs_dir):
    async def measure():
        gaps = []

        async def tick():
            last = time.monotonic()
            while True:
                await asyncio.sleep(0.01)
                now = time.monotonic()
                gaps.append(now - last)
                last = now

        ticker = asyncio.create_task(tick())
        await run_job("selftest.echo", {"a": os.urandom(8 * MiB)}, {}, budget())
        await run_job("selftest.hold", {}, {"secret": "s", "wait_s": 0.5}, budget())
        ticker.cancel()
        return gaps

    gaps = asyncio.run(measure())
    assert len(gaps) > 50 and max(gaps) < 0.25, max(gaps)


# --- fail closed -------------------------------------------------------------------------------------


@pytest.mark.parametrize("step", lockdown.STEPS)
def test_a_lockdown_step_that_fails_stops_the_job_before_the_converter_runs(jobs_dir, tmp_path, step):
    marker = tmp_path / "converter-ran"
    with pytest.raises(SandboxUnavailable) as caught:
        job("selftest.touch", params={"path": str(marker)}, fail_at=step)
    assert "the document sandbox is not available" in str(caught.value)
    assert f"lockdown step {step}" in str(caught.value)
    assert not marker.exists()
    assert leftovers(jobs_dir) == []


def test_the_same_converter_runs_when_nothing_fails(jobs_dir):
    with pytest.raises(ConverterFailed):
        job("selftest.touch", params={"path": str(jobs_dir.parent / "converter-ran")})
    assert not (jobs_dir.parent / "converter-ran").exists()
    assert job("selftest.touch", params={"path": "inside.txt"}).data == {"ran": True}


# --- the post-install check --------------------------------------------------------------------------


def test_the_sandbox_check_passes_here(jobs_dir, capsys):
    assert sandbox_check.main() == 0
    out = capsys.readouterr().out
    assert out.count("ok  ") == 6 and "FAIL" not in out
    assert leftovers(jobs_dir) == []


def test_the_sandbox_check_reports_a_failure(jobs_dir, monkeypatch):
    def two(env: dict[str, str], hub_pid: int) -> list[sandbox_check.Check]:
        return [("bad", "selftest.refuse", {"message": "no"}, lambda d: True), ("odd", "selftest.noop", {}, lambda d: False)]

    monkeypatch.setattr(sandbox_check, "checks", two)
    results = asyncio.run(sandbox_check.check({}))
    assert results == [("bad", False, "ConversionError: no"), ("odd", False, "unexpected result None")]


def results_of(checks: list[sandbox_check.Check], data: dict[str, Any]) -> dict[str, bool]:
    """Each check's verdict on a result: data[converter] is what the job returned."""
    return {description: passes(data[converter]) for description, converter, _, passes in checks}


def test_each_denial_check_needs_its_own_error_for_every_target(jobs_dir, tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    env = {"STATE_DIRECTORY": str(state), "CREDENTIALS_DIRECTORY": str(tmp_path / "no-such-dir")}
    checks = sandbox_check.checks(env, os.getpid())
    places = [p for p in sandbox_check.secret_places(env) if os.path.lexists(p)] + [str(jobs_dir)]
    assert checks[-1][2] == {"paths": places} and str(state) in places and str(tmp_path / "no-such-dir") not in places
    locked = {"ppid": os.getpid(), "root": "EACCES", "socket": "EPERM", "pid": 1}
    good = {"selftest.locked": locked, "selftest.tcp_connect": {"tcp": "EPERM"},
            "selftest.run_programs": dict.fromkeys(sandbox_check.PROGRAMS, "EPERM"),
            "selftest.library_markdown": {"html": "<h1>ok</h1>"}, "selftest.library_pdf": {"bytes": 1},
            "selftest.open_paths": dict.fromkeys(places, "EACCES")}
    assert set(results_of(checks, good).values()) == {True}
    no_lockdown = {
        "selftest.locked": [{**locked, "root": "ok"}, {**locked, "ppid": 1}, {"root": "EACCES", "socket": "EPERM"}, None],
        "selftest.tcp_connect": [{"tcp": "ECONNREFUSED"}, {"tcp": "ok"}, {}],
        "selftest.run_programs": [{"exec": "EPERM", "fork": "EPERM"}, {**good["selftest.run_programs"], "fork": "EAGAIN"}],
        "selftest.open_paths": [{places[0]: "EACCES"}, {**good["selftest.open_paths"], places[-1]: "ENOENT"},
                                {**good["selftest.open_paths"], "/elsewhere": "EACCES"}, {}],
    }
    for converter, results in no_lockdown.items():
        for result in results:
            verdicts = results_of(checks, {**good, converter: result})
            assert [d for d, ok in verdicts.items() if not ok] == [c[0] for c in checks if c[1] == converter], result


def test_the_open_check_always_asks_about_the_job_directories(jobs_dir):
    assert sandbox_check.closed_places({}) == [p for p in sandbox_check.SECRET_PLACES if os.path.lexists(p)] + [str(jobs_dir)]


# --- cost --------------------------------------------------------------------------------------------


def test_a_fresh_locked_down_worker_per_job_is_cheap(jobs_dir):
    times, seen = [], []
    for _ in range(5):
        started = time.monotonic()
        seen.append(job("selftest.locked").data)
        times.append(time.monotonic() - started)
    assert all((s["ppid"], s["root"], s["socket"]) == (os.getpid(), "EACCES", "EPERM") for s in seen), seen
    assert len({s["pid"] for s in seen}) == 5, "each job has a worker of its own"
    assert statistics.median(times) < 1.0, times


# --- a hostile worker's reply ------------------------------------------------------------------------


def forged(header: str, exit: int | str = 0, pad: int = 0) -> Any:
    """What run_job makes of a worker that writes this header itself and ends with exit."""
    try:
        return job("selftest.forge", params={"header": header, "exit": exit, "pad": pad})
    except Exception as e:
        return e


OK_HEADER = '{"status": "ok", "files": [], "data": {"forged": true}}'


def test_a_forged_frame_from_a_worker_that_exits_cleanly_counts(jobs_dir):
    assert forged(OK_HEADER) == Converted({"forged": True})


@pytest.mark.parametrize(
    ("header", "exit", "pad"),
    [
        (OK_HEADER, "kill", 0),
        (OK_HEADER, 1, 0),
        (OK_HEADER, 0, sandbox_protocol.MAX_HEADER),
        ('{"status": "ok", "files": [], "data": ' + "[" * 100_000 + "]" * 100_000 + "}", 0, 0),
        ('{"status": "ok", "files": [], "data": ' + "[" * 40 + "]" * 40 + "}", 0, 0),
        ('{"status": "converter_failed", "error": "E", "frames": 7, "files": []}', 0, 0),
        ('{"status": "unavailable", "step": ["x"], "reason": "r", "files": []}', 3, 0),
    ],
    ids=["ok-then-killed", "ok-then-exit-1", "header-over-its-limit", "nested-100000", "nested-41", "frames-not-a-list",
         "step-not-text"],
)
def test_a_reply_the_hub_cannot_use_is_a_crash_not_a_hub_error(jobs_dir, caplog, header, exit, pad):
    outcome = forged(header, exit, pad)
    assert isinstance(outcome, SandboxCrashed), outcome
    assert "without a result" in str(outcome) or "too much CPU time or memory" in str(outcome)
    assert all(r.getMessage().isprintable() for r in caplog.records)
    assert leftovers(jobs_dir) == []


def test_worker_text_reaches_the_log_and_claude_as_one_short_line(jobs_dir, caplog):
    reason = "no Landlock\nERROR forged log line\x1b[31m" + "r" * 10_000
    outcome = forged(json.dumps({"status": "unavailable", "step": "landlock\nX", "reason": reason, "files": []}), 3)
    assert isinstance(outcome, SandboxUnavailable)
    assert str(outcome).isprintable() and "\\nERROR forged log line\\x1b[31m" in str(outcome)
    assert len(str(outcome)) < 600
    logged = [r.getMessage() for r in caplog.records if "not available" in r.getMessage()]
    assert len(logged) == 1 and logged[0].isprintable() and len(logged[0]) < 500
