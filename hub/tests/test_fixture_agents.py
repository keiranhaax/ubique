"""The test agents never outlive the pytest that started them.

A pytest killed from outside (the stop hook's `timeout`, a closed terminal, SIGKILL) runs no fixture
teardown, and the agents run in sessions of their own, so a signal to pytest's process group misses them.
conftest.launch_agent therefore asks the kernel to send each agent SIGTERM when its parent dies. Here a
stand-in for pytest starts an agent through launch_agent, starts a process session in it, and is killed.
"""

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent

PARENT = """
import json, sys, time
from pathlib import Path

import httpx

sys.path.insert(0, sys.argv[1])
from conftest import launch_agent

agent = launch_agent(Path(sys.argv[2]), Path(sys.argv[3]), "orphan-check")
token = agent.token_file.read_text().strip()
session = httpx.post(
    agent.url + "/v1/proc/start",
    json={"command": "sleep 300", "wait_ms": 100},
    headers={"Authorization": "Bearer " + token},
    timeout=10,
).json()
report = {"agent": agent.process.pid, "session": session["pid"]}
Path(sys.argv[3], "report.json").write_text(json.dumps(report))
time.sleep(120)
"""


def running(pid: int) -> bool:
    """True while pid exists and is not a zombie waiting to be reaped. A process that ends while its stat
    file is being read makes the read fail with ESRCH (ProcessLookupError): gone as well."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def wait_for_report(parent: subprocess.Popen, path: Path) -> dict:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and parent.poll() is None:
        if path.exists():
            return json.loads(path.read_text())
        time.sleep(0.05)
    pytest.fail(f"the stand-in pytest never started its agent (exit {parent.poll()})")


def wait_until_gone(pids: list[int], timeout_s: float) -> list[int]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        alive = [pid for pid in pids if running(pid)]
        if not alive:
            return []
        time.sleep(0.05)
    return [pid for pid in pids if running(pid)]


@pytest.mark.skipif(sys.platform != "linux", reason="the parent-death signal is Linux's")
@pytest.mark.parametrize("how", [signal.SIGKILL, signal.SIGTERM], ids=["SIGKILL", "SIGTERM"])
def test_an_agent_and_its_sessions_die_with_the_pytest_that_started_them(agent_binary, tmp_path, how):
    root = tmp_path / "agent"
    root.mkdir()
    parent = subprocess.Popen(
        [sys.executable, "-c", PARENT, str(TESTS), str(agent_binary), str(root)],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        start_new_session=True,
    )
    report: dict = {}
    try:
        report = wait_for_report(parent, root / "report.json")
        assert running(report["agent"]) and running(report["session"])
        parent.send_signal(how)
        parent.wait(timeout=10)
        left = wait_until_gone([report["agent"], report["session"]], timeout_s=20)
        assert not left, f"still running after the stand-in pytest died: {left}"
    finally:
        cleanup(parent, [report.get("agent"), report.get("session")])


def cleanup(parent: subprocess.Popen, pids: list[int | None]) -> None:
    """Whatever the outcome, leave nothing running."""
    if parent.poll() is None:
        parent.kill()
        parent.wait()
    for pid in pids:
        if pid is not None and running(pid):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
