"""What a converter cannot do inside the sandbox: reach the network, read or write outside its job
directory, run programs, or signal other processes. Each probe also runs in the test process (outside
the sandbox) where that is safe, to show the same action works there."""

import asyncio
import os
import secrets
import signal
import socket
import stat
import subprocess
import tempfile
from pathlib import Path

import pytest

from test_documents_sandbox import budget, job, jobs_dir, leftovers, wait_until  # noqa: F401  (jobs_dir is a fixture)
from ubique_hub.documents import selftest
from ubique_hub.documents.sandbox import run_job
from ubique_hub.documents.types import SandboxCrashed

DENIED = ("EACCES", "EPERM")


@pytest.fixture
def listener():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    server.settimeout(0.3)
    yield server
    server.close()


def pending_connection(server: socket.socket) -> bool:
    try:
        conn, _ = server.accept()
    except TimeoutError:
        return False
    conn.close()
    return True


# --- network -----------------------------------------------------------------------------------------


def test_a_tcp_connect_to_a_local_listener_works_outside_and_fails_inside(jobs_dir, listener):
    params = {"host": "127.0.0.1", "port": listener.getsockname()[1]}
    assert selftest.tcp_connect({}, params).data == {"tcp": "ok"}
    assert pending_connection(listener)
    assert job("selftest.tcp_connect", params=params).data == {"tcp": "EPERM"}
    assert not pending_connection(listener)


def test_the_renderer_cannot_reach_port_3211(jobs_dir):
    params = {"host": "127.0.0.1", "port": 3211}
    if selftest.tcp_connect({}, params).data != {"tcp": "ok"}:
        pytest.skip("nothing listens on 127.0.0.1:3211 here")
    assert job("selftest.tcp_connect", params=params).data == {"tcp": "EPERM"}


@pytest.fixture
def other_listeners():
    """A UDP receiver, a unix socket at a path and one with an abstract name, all listening."""
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.1", 0))
    udp.settimeout(0.3)
    directory = tempfile.mkdtemp(prefix="ubique-sock-")
    path = os.path.join(directory, "s")
    unix = socket.socket(socket.AF_UNIX)
    unix.bind(path)
    unix.listen()
    unix.settimeout(0.3)
    name = f"ubique-test-{secrets.token_hex(6)}"
    abstract = socket.socket(socket.AF_UNIX)
    abstract.bind("\0" + name)
    abstract.listen()
    abstract.settimeout(0.3)
    yield {"udp_port": udp.getsockname()[1], "unix_path": path, "abstract_name": name}, (udp, unix, abstract)
    for s in (udp, unix, abstract):
        s.close()
    os.unlink(path)
    os.rmdir(directory)


def test_udp_unix_abstract_and_netlink_sockets_cannot_be_made_inside(jobs_dir, other_listeners):
    params, (udp, unix, abstract) = other_listeners
    outside = selftest.sockets({}, params).data
    assert outside == {"udp": "ok", "unix_path": "ok", "unix_abstract": "ok", "netlink": "ok", "socketpair": "ok"}
    assert udp.recv(10) == b"x" and pending_connection(unix) and pending_connection(abstract)
    inside = job("selftest.sockets", params=params).data
    assert inside == {"udp": "EPERM", "unix_path": "EPERM", "unix_abstract": "EPERM", "netlink": "EPERM", "socketpair": "EPERM"}
    with pytest.raises(TimeoutError):
        udp.recv(10)
    assert not pending_connection(unix) and not pending_connection(abstract)


# --- files -------------------------------------------------------------------------------------------


def test_reads_outside_the_job_directory_fail(jobs_dir, tmp_path):
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("not for the sandbox")
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    (state_dir / "audit.sqlite3").write_bytes(b"SQLite format 3\x00")
    ours = [str(outside_file), str(state_dir), str(state_dir / "audit.sqlite3"), "/etc/passwd", str(Path.home())]
    assert set(selftest.open_paths({}, {"paths": ours}).data.values()) == {"ok"}
    inside = job("selftest.open_paths", params={"paths": ours}).data
    assert inside == dict.fromkeys(ours, "EACCES")


@pytest.mark.parametrize(
    "path",
    [
        str(Path.home() / ".config/ubique-agent/token"),
        str(Path.home() / ".config/ubique-agent"),
        "/etc/ubique-hub",
        "/etc/ubique-hub/hub_secret",
        "/run/credentials",
        "/var/lib/ubique-hub",
        "/var/lib/private/ubique-hub",
        "/proc/self/environ",
        "/proc/1/cmdline",
        "/tmp",
        "/",
    ],
)
def test_the_hubs_and_agents_secrets_cannot_be_opened(jobs_dir, path):
    """Only the sandboxed open is attempted: the test never opens these itself."""
    result = job("selftest.open_paths", params={"paths": [path]}).data[path]
    assert result != "ok"
    if os.path.lexists(path):
        assert result in DENIED


def test_another_jobs_directory_cannot_be_read(jobs_dir):
    async def two_jobs():
        holder = asyncio.create_task(run_job("selftest.hold", {}, {"secret": "job A", "wait_s": 20}, budget()))
        await wait_until(lambda: any(jobs_dir.glob("*/secret.txt")))
        other = next(jobs_dir.glob("*/secret.txt")).parent
        paths = [str(other / "secret.txt"), str(other), str(other / "in"), str(jobs_dir)]
        probe = await run_job("selftest.open_paths", {}, {"paths": paths}, budget())
        writes = await run_job("selftest.write_paths", {}, {"paths": [str(other / "planted.txt")]}, budget())
        (other / "release").write_text("")
        return other, probe.data, writes.data, await holder

    other, probe, writes, held = asyncio.run(two_jobs())
    assert set(probe.values()) == {"EACCES"}
    assert writes == {str(other / "planted.txt"): "EACCES"}
    assert held.data == {"cwd": str(other), "released": True}
    assert leftovers(jobs_dir) == []


def test_writes_outside_the_job_directory_fail_and_inside_work(jobs_dir, tmp_path):
    outside = [str(tmp_path / "planted.txt"), f"/tmp/ubique-sandbox-test-{secrets.token_hex(6)}", str(jobs_dir / "x")]
    inside = ["inside.txt", "tmp/scratch.bin", "cache/fontconfig.txt"]
    result = job("selftest.write_paths", params={"paths": outside + inside}).data
    assert result == {**dict.fromkeys(outside, "EACCES"), **dict.fromkeys(inside, "ok")}
    assert not any(os.path.exists(p) for p in outside)


# --- programs and signals ----------------------------------------------------------------------------


def test_no_program_or_child_process_can_be_started(jobs_dir):
    assert job("selftest.run_programs").data == {"exec": "EPERM", "fork": "EPERM", "subprocess": "EPERM"}


def test_the_hub_and_other_processes_cannot_be_signalled(jobs_dir):
    victim = subprocess.Popen(["sleep", "60"])
    try:
        assert selftest.signal_processes({}, {"pids": [os.getpid(), victim.pid], "signal": 0}).data == {
            str(os.getpid()): "ok", str(victim.pid): "ok"}
        probe = job("selftest.signal_processes", params={"pids": [os.getpid(), victim.pid], "signal": 0}).data
        assert probe == {str(os.getpid()): "EPERM", str(victim.pid): "EPERM"}
        kill = job("selftest.signal_processes", params={"pids": [victim.pid], "signal": int(signal.SIGTERM)}).data
        assert kill == {str(victim.pid): "EPERM"}
        assert victim.poll() is None
    finally:
        victim.kill()
        victim.wait()


# --- metadata ----------------------------------------------------------------------------------------

BAD_DESCRIPTOR = {"inotify_add_watch", "fanotify_mark", "open_by_handle_at"}
"""Calls the probe gives descriptor -1: EBADF from the kernel outside, EPERM from the filter inside, which
answers first."""


def prepared(path: Path) -> Path:
    """A file outside the job directory, owned by the test's (and the worker's) user."""
    path.write_text("outside the job directory")
    path.chmod(0o600)
    os.setxattr(path, "user.keep", b"1")
    os.utime(path, ns=(5 * 10**9, 7 * 10**9))
    return path


def file_state(path: Path) -> tuple[int, int, dict[str, bytes], tuple[int, int]]:
    """Mode, mtime, extended attributes and owner."""
    st = os.stat(path)
    return stat.S_IMODE(st.st_mode), st.st_mtime_ns, {n: os.getxattr(path, n) for n in os.listxattr(path)}, (st.st_uid, st.st_gid)


def test_metadata_calls_work_outside_and_are_denied_inside_leaving_the_file_as_it_was(jobs_dir, tmp_path):
    mount_id = selftest.mount_ids()[0]
    control = prepared(tmp_path / "control.txt")
    params = {"path": str(control), "own": str(tmp_path / "own.txt"), "mount_id": mount_id}
    outside = selftest.metadata({}, params).data
    calls = list(outside["denied"])
    assert outside["denied"] == {name: "EBADF" if name in BAD_DESCRIPTOR else "ok" for name in calls}
    # The calls took effect (fchmodat2 set the last mode, setxattrat added user.c, removexattrat removed
    # user.keep): each number the policy uses is the call it names.
    assert file_state(control)[:3] == (selftest.SET_MODES[-1], selftest.SET_TIME_NS, {"user.c": b"1"})

    target = prepared(tmp_path / "target.txt")
    before = file_state(target)
    inside = job("selftest.metadata", params={**params, "path": str(target), "own": "own.txt"}).data
    assert inside["denied"] == dict.fromkeys(calls, "EPERM")
    assert file_state(target) == before
    assert inside["readable"] == {"stat": "ok", "access": "ok", "statvfs": "ok"}, "what Landlock and the filter leave"
    assert leftovers(jobs_dir) == []


def test_the_metadata_probe_covers_every_class_the_policy_denies():
    calls = set(selftest.path_calls("/x")) | set(selftest.descriptor_calls(0, 0)) | set(selftest.other_calls(0))
    assert calls == {
        "chmod", "fchmodat2", "chown", "lchown", "utime", "setxattr", "lsetxattr", "setxattrat", "getxattr", "lgetxattr",
        "getxattrat", "listxattr", "llistxattr", "listxattrat", "removexattr", "lremovexattr", "removexattrat",
        "file_getattr", "file_setattr", "name_to_handle_at", "inotify_add_watch", "fanotify_mark", "fchmod", "fchown",
        "futimens", "fsetxattr", "fgetxattr", "flistxattr", "fremovexattr", "FS_IOC_SETFLAGS", "FS_IOC_FSSETXATTR",
        "flock", "F_SETLEASE", "F_NOTIFY", "inotify_init1", "fanotify_init", "open_by_handle_at", "listmount",
        "statmount",
    }


def test_open_tree_attr_by_number_works_outside_and_kills_the_worker(jobs_dir):
    assert selftest.forbidden_call({}, {"call": "open_tree_attr"}).data >= 0
    with pytest.raises(SandboxCrashed, match="forbidden operation"):
        job("selftest.forbidden_call", params={"call": "open_tree_attr"})
    assert leftovers(jobs_dir) == []
