"""In-process unit tests for the sandbox's pure helpers and for the lockdown, worker and process
runner with fakes. The real sandbox is tested through run_job in test_documents_sandbox*.py; these cover
the code paths a worker subprocess runs, which coverage cannot see there."""

import asyncio
import errno
import fcntl
import json
import os
import resource
import signal
import stat
import sys
import time
from pathlib import Path

import pytest

from ubique_hub.documents import (
    lockdown,
    lockdown_landlock,
    lockdown_paths,
    lockdown_seccomp,
    sandbox,
    sandbox_job,
    sandbox_process,
    sandbox_protocol,
    selftest,
    worker,
)
from ubique_hub.documents.lockdown_landlock import READ, READ_WRITE, PathRule
from ubique_hub.documents.sandbox import Job, Limits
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

# --- sandbox_protocol --------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["a", "doc.pdf", "A-b_c.9", "x" * 64])
def test_plain_names_are_accepted(name):
    assert sandbox_protocol.is_plain_name(name)


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "../x", "x" * 65, "a b", "é", None, 3])
def test_other_names_are_refused(name):
    assert not sandbox_protocol.is_plain_name(name)


def test_converter_names_split_into_module_and_function():
    assert sandbox_protocol.split_converter("images_convert.render_image") == ("images_convert", "render_image")
    assert sandbox_protocol.split_converter("selftest.echo") == ("selftest", "echo")


@pytest.mark.parametrize(
    "name",
    ["selftest", "a.b.c", "_private.f", "selftest._hidden", ".f", "m.", "sandbox.run_job", "sandbox_job.fill",
     "worker.main", "lockdown.apply", "lockdown_seccomp.install", "types.Converted", "os.system x", 42, None],
)
def test_bad_converter_names_are_refused(name):
    with pytest.raises(ValueError, match="not a converter name"):
        sandbox_protocol.split_converter(name)


def test_frames_round_trip():
    files = {"a.bin": b"\x00\x01", "empty": b"", "b.txt": b"hello"}
    header, out = sandbox_protocol.decode_frame(sandbox_protocol.encode_frame({"status": "ok", "data": [1]}, files))
    assert header["status"] == "ok" and header["data"] == [1]
    assert out == files


def frame_with(header: dict, body: bytes = b"") -> bytes:
    head = json.dumps(header).encode()
    return sandbox_protocol.MAGIC + len(head).to_bytes(4, "big") + head + body


@pytest.mark.parametrize(
    ("frame", "problem"),
    [
        (b"", "no result"),
        (b"XXXX\x00\x00\x00\x02{}", "no result"),
        (sandbox_protocol.MAGIC + (3).to_bytes(4, "big") + b"{x}", "not JSON"),
        (frame_with([]), "no status"),
        (frame_with({"status": "ok"}), "no status"),
        (frame_with({"status": "ok", "files": [["a", 3]]}, b"ab"), "does not match"),
        (frame_with({"status": "ok", "files": [["a", 1]]}, b"abc"), "does not match"),
        (frame_with({"status": "ok", "files": [["a", 1], ["a", 1]]}, b"ab"), "twice"),
        (frame_with({"status": "ok", "files": [["../a", 1]]}, b"a"), "bad name"),
        (frame_with({"status": "ok", "files": [["a", -1]]}), "bad name or size"),
        (frame_with({"status": "ok", "files": [["a", True]]}, b"a"), "bad name or size"),
        (frame_with({"status": "ok", "files": ["a"]}), "bad name or size"),
    ],
)
def test_malformed_frames_are_refused(frame, problem):
    with pytest.raises(ProtocolError, match=problem):
        sandbox_protocol.decode_frame(frame)


def raw_frame(head: bytes, body: bytes = b"") -> bytes:
    return sandbox_protocol.MAGIC + len(head).to_bytes(4, "big") + head + body


def nested(levels: int) -> bytes:
    """A header whose data nests lists so that the header has this many levels in all."""
    inner = levels - 1
    return b'{"status": "ok", "files": [], "data": ' + b"[" * inner + b"]" * inner + b"}"


def test_a_header_over_its_own_limit_is_refused_before_it_is_read():
    limit = sandbox_protocol.MAX_HEADER
    assert limit <= Limits().output_bytes // 8
    head = b'{"status": "ok", "files": [], "data": "'
    exact = head + b"x" * (limit - len(head) - 2) + b'"}'
    assert len(exact) == limit and sandbox_protocol.decode_frame(raw_frame(exact))[0]["status"] == "ok"
    with pytest.raises(ProtocolError, match="larger than"):
        sandbox_protocol.decode_frame(raw_frame(exact + b" "))
    with pytest.raises(ProtocolError, match="larger than"):
        sandbox_protocol.decode_frame(sandbox_protocol.MAGIC + (0xFFFFFFFF).to_bytes(4, "big") + b"{}")


@pytest.mark.parametrize("levels", [sandbox_protocol.MAX_DEPTH + 1, 900, 100_000])
def test_a_header_nested_too_deep_is_a_protocol_error(levels):
    with pytest.raises(ProtocolError, match="nested"):
        sandbox_protocol.decode_frame(raw_frame(nested(levels)))


def nested_value(levels: int) -> list:
    value: list = []
    for _ in range(levels - 1):
        value = [value]
    return value


def test_a_header_at_the_depth_limit_is_read():
    header, _ = sandbox_protocol.decode_frame(raw_frame(nested(sandbox_protocol.MAX_DEPTH)))
    assert header["status"] == "ok"
    sandbox_protocol.check_depth(nested_value(sandbox_protocol.MAX_DEPTH))
    sandbox_protocol.check_depth({"a": [1, {"b": "c"}], "d": [], "e": "f"})
    with pytest.raises(ProtocolError, match="deeper than"):
        sandbox_protocol.check_depth({"x": 1, "y": nested_value(sandbox_protocol.MAX_DEPTH)})


@pytest.mark.parametrize(
    "header",
    [
        {"status": "conversion_error"},
        {"status": "conversion_error", "message": ["x"]},
        {"status": "bad_converter", "message": 3},
        {"status": "unavailable", "step": "landlock"},
        {"status": "unavailable", "step": {"x": 1}, "reason": "no"},
        {"status": "converter_failed", "error": "E", "frames": 5},
        {"status": "converter_failed", "error": "E", "frames": ["a", 1]},
        {"status": "converter_failed", "error": None, "frames": []},
    ],
)
def test_a_failure_status_with_fields_of_the_wrong_type_is_a_protocol_error(header):
    with pytest.raises(ProtocolError, match="has no valid"):
        sandbox_protocol.decode_frame(sandbox_protocol.encode_frame(header))


def test_each_status_has_its_exit_code():
    assert sandbox_protocol.exit_code("unavailable") == sandbox_protocol.UNAVAILABLE_EXIT == 3
    assert {sandbox_protocol.exit_code(s) for s in ("ok", "conversion_error", "converter_failed", "memory", "x")} == {0}


def test_requests_round_trip_and_refuse_bad_params_or_names():
    raw = sandbox_protocol.encode_request("selftest.echo", {"k": [1, "v"]}, ["a.bin"])
    assert sandbox_protocol.decode_request(raw) == ("selftest.echo", {"k": [1, "v"]}, ["a.bin"])
    with pytest.raises(ValueError, match="JSON-serialisable"):
        sandbox_protocol.encode_request("selftest.echo", {"k": object()}, [])
    with pytest.raises(ProtocolError, match="plain name"):
        sandbox_protocol.decode_request(json.dumps({"converter": "x.y", "params": {}, "inputs": ["../etc"]}).encode())


# --- lockdown_landlock -------------------------------------------------------------------------------


def test_handled_rights_follow_the_abi():
    assert lockdown_landlock.handled_fs(1) == (1 << 13) - 1
    assert lockdown_landlock.handled_fs(4) == (1 << 15) - 1
    assert lockdown_landlock.handled_fs(8) == (1 << 16) - 1
    assert lockdown_landlock.handled_fs(9) == (1 << 17) - 1


def test_rules_on_files_carry_only_file_rights():
    handled = lockdown_landlock.handled_fs(6)
    assert lockdown_landlock.granted(READ_WRITE, handled, stat.S_IFDIR) == READ_WRITE
    assert lockdown_landlock.granted(READ_WRITE, handled, stat.S_IFREG) == (
        lockdown_landlock.FS_READ_FILE | lockdown_landlock.FS_WRITE_FILE | lockdown_landlock.FS_TRUNCATE
    )
    assert lockdown_landlock.granted(lockdown_landlock.FS_RESOLVE_UNIX, handled, stat.S_IFDIR) == 0


class FakeKernel:
    def __init__(self, abi: int = 8):
        self._abi = abi
        self.rules: list[tuple[int, str]] = []
        self.restricted = False
        self.created: tuple[int, int, int] | None = None

    def abi(self) -> int:
        return self._abi

    def create_ruleset(self, fs: int, net: int, scoped: int) -> int:
        self.created = (fs, net, scoped)
        return os.open("/dev/null", os.O_RDONLY)

    def add_path_rule(self, ruleset_fd: int, access: int, path_fd: int) -> None:
        self.rules.append((access, os.readlink(f"/proc/self/fd/{path_fd}")))

    def restrict_self(self, ruleset_fd: int) -> None:
        self.restricted = True


def test_restrict_handles_everything_and_grants_only_the_rules(tmp_path):
    (tmp_path / "file").write_text("x")
    kernel = FakeKernel()
    rules = [PathRule(str(tmp_path), READ_WRITE, required=True), PathRule(str(tmp_path / "file"), READ),
             PathRule(str(tmp_path / "missing"), READ)]
    lockdown_landlock.restrict(rules, kernel)
    assert kernel.created == (lockdown_landlock.handled_fs(8), 3, 3)
    assert kernel.rules == [(READ_WRITE, str(tmp_path)), (lockdown_landlock.FS_READ_FILE, str(tmp_path / "file"))]
    assert kernel.restricted


def test_restrict_refuses_an_old_kernel_and_a_missing_required_path(tmp_path):
    with pytest.raises(lockdown_landlock.LandlockUnavailable, match="ABI 5"):
        lockdown_landlock.restrict([], FakeKernel(abi=5))
    kernel = FakeKernel()
    with pytest.raises(FileNotFoundError):
        lockdown_landlock.restrict([PathRule(str(tmp_path / "gone"), READ_WRITE, required=True)], kernel)
    assert not kernel.restricted


def test_the_real_landlock_calls_work_up_to_restricting(tmp_path):
    kernel = lockdown_landlock.Syscalls()
    assert kernel.abi() >= lockdown_landlock.MIN_ABI
    ruleset = kernel.create_ruleset(lockdown_landlock.handled_fs(kernel.abi()), 3, 3)
    try:
        fd = os.open(tmp_path, os.O_PATH)
        kernel.add_path_rule(ruleset, READ, fd)
        os.close(fd)
        with pytest.raises(OSError):
            kernel.add_path_rule(ruleset, READ, 999_999)
    finally:
        os.close(ruleset)


# --- lockdown_seccomp --------------------------------------------------------------------------------


METADATA_CALLS = (
    "chmod", "fchmod", "fchmodat", "fchmodat2", "chown", "lchown", "fchown", "fchownat", "utime", "utimes", "futimesat",
    "utimensat", "setxattr", "lsetxattr", "fsetxattr", "setxattrat", "removexattr", "lremovexattr", "fremovexattr",
    "removexattrat", "getxattr", "lgetxattr", "fgetxattr", "getxattrat", "listxattr", "llistxattr", "flistxattr",
    "listxattrat", "file_getattr", "file_setattr", "inotify_init", "inotify_init1", "inotify_add_watch", "fanotify_init",
    "fanotify_mark", "flock", "name_to_handle_at", "open_by_handle_at", "statmount", "listmount",
)


def test_every_policy_entry_has_a_reason_and_a_known_action():
    for rule in lockdown_seccomp.POLICY:
        assert rule.reason and rule.action in ("errno", "kill")
    entries = [(n, rule.arg) for rule in lockdown_seccomp.POLICY for n in rule.syscalls]
    assert len(entries) == len(set(entries))
    names = {n for n, _ in entries}
    for required in ("socket", "socketpair", "ptrace", "process_vm_readv", "process_vm_writev", "mount", "bpf",
                     "keyctl", "io_uring_setup", "io_uring_enter", "io_uring_register", "execve", "execveat", "clone",
                     "open_tree_attr", "quotactl_fd", *METADATA_CALLS):
        assert required in names
    commands = {(n, rule.arg.b) for rule in lockdown_seccomp.POLICY for n in rule.syscalls if n in ("ioctl", "fcntl")}
    assert commands == {("ioctl", lockdown_seccomp.FS_IOC_SETFLAGS), ("ioctl", lockdown_seccomp.FS_IOC_FSSETXATTR),
                        ("fcntl", lockdown_seccomp.F_SETLEASE), ("fcntl", lockdown_seccomp.F_NOTIFY)}


def test_commands_match_only_their_low_32_bits():
    arg = lockdown_seccomp.command(lockdown_seccomp.F_NOTIFY)
    assert (arg.index, arg.op, arg.a, arg.b) == (1, lockdown_seccomp.CMP_MASKED_EQ, 0xFFFFFFFF, 1026)


def test_every_policy_name_is_enforced_on_this_machine():
    lib = lockdown_seccomp.Libseccomp()
    machine = os.uname().machine
    for rule in lockdown_seccomp.POLICY:
        for name in rule.syscalls:
            number = lockdown_seccomp.syscall_number(lib, name, machine)
            assert number is not None or name in lockdown_seccomp.ABSENT[machine], name
    for name, number in lockdown_seccomp.NUMBERS[machine].items():
        assert lib.resolve(name) in (-1, number), name
    for name in lockdown_seccomp.ABSENT[machine]:
        assert lib.resolve(name) < -1, name


class Resolver:
    """libseccomp's name lookup: socket is 198, fork has no number here, the rest are unknown."""

    def resolve(self, name: str) -> int:
        return {"socket": 198, "fork": -10156, "statmount": -1}.get(name, -1)


@pytest.fixture
def table(monkeypatch):
    monkeypatch.setattr(lockdown_seccomp, "NUMBERS", {"arm": {"statmount": 457, "socket": 198}, "odd": {"socket": 41}})
    monkeypatch.setattr(lockdown_seccomp, "ABSENT", {"arm": frozenset({"fork"})})


def test_a_name_is_numbered_by_libseccomp_then_by_the_table_or_marked_absent(table):
    lib = Resolver()
    assert lockdown_seccomp.syscall_number(lib, "socket", "arm") == 198
    assert lockdown_seccomp.syscall_number(lib, "statmount", "arm") == 457
    assert lockdown_seccomp.syscall_number(lib, "fork", "arm") is None
    assert lockdown_seccomp.syscall_numbers(lib, ["fork", "socket", "statmount"], "arm") == [198, 457]


@pytest.mark.parametrize(
    ("name", "machine", "words"),
    [
        ("setxattrat", "arm", "does not know the system call setxattrat on arm"),
        ("fork", "x86_64", "does not know the system call fork on x86_64"),
        ("statmount", "x86_64", "neither numbers it"),
        ("socket", "odd", "libseccomp numbers socket 198, NUMBERS says 41"),
    ],
)
def test_a_name_the_policy_cannot_enforce_is_an_error(table, name, machine, words):
    with pytest.raises(lockdown_seccomp.PolicyError, match=words):
        lockdown_seccomp.syscall_number(Resolver(), name, machine)


class NeverLoaded(lockdown_seccomp.Libseccomp):
    """The real libseccomp, except that loading a filter (into the test process) is a test failure."""

    def load(self, ctx: int) -> None:
        raise AssertionError("a filter was loaded")


def test_an_unknown_name_fails_the_seccomp_step_before_anything_is_loaded():
    policy = [lockdown_seccomp.Rule(("socket", "no_such_call"), "errno", "r")]
    with pytest.raises(lockdown.LockdownError) as caught:
        lockdown.run_step("seccomp", lambda: lockdown_seccomp.install(policy, NeverLoaded()), "")
    assert caught.value.step == "seccomp"
    assert caught.value.reason.startswith("PolicyError: libseccomp does not know the system call no_such_call")


def test_action_values():
    kill = lockdown_seccomp.Rule(("ptrace",), "kill", "r")
    refuse = lockdown_seccomp.Rule(("socket",), "errno", "r")
    missing = lockdown_seccomp.Rule(("clone3",), "errno", "r", code=errno.ENOSYS)
    assert lockdown_seccomp.action_value(kill) == lockdown_seccomp.ACT_KILL_PROCESS
    assert lockdown_seccomp.action_value(refuse) == lockdown_seccomp.ACT_ERRNO | errno.EPERM
    assert lockdown_seccomp.action_value(missing) == lockdown_seccomp.ACT_ERRNO | errno.ENOSYS


def test_argument_filters_become_one_comparison():
    assert lockdown_seccomp.arg_array(None) == (0, None)
    count, array = lockdown_seccomp.arg_array(lockdown_seccomp.Arg(0, lockdown_seccomp.CMP_MASKED_EQ, 0x10000, 0))
    assert count == 1 and array[0].op == lockdown_seccomp.CMP_MASKED_EQ and array[0].datum_a == 0x10000


def test_the_real_policy_builds_into_a_bpf_program():
    lib = lockdown_seccomp.Libseccomp()
    ctx = lockdown_seccomp.build(lockdown_seccomp.POLICY, lib)
    read_end, write_end = os.pipe()
    try:
        lib.export(ctx, write_end)
        os.close(write_end)
        program = os.read(read_end, 1 << 20)
    finally:
        lib.release(ctx)
        os.close(read_end)
    assert len(program) % 8 == 0 and len(program) > 100 * 8


class FakeSeccomp:
    def __init__(self, fail_on: str = ""):
        self.calls: list[str] = []
        self.fail_on = fail_on

    def new(self) -> int:
        return 1

    def resolve(self, name: str) -> int:
        """7, like a known name; -1 for "unknown" and for the names libseccomp 2.5.5 does not know (NUMBERS)."""
        return -1 if name == "unknown" or name in lockdown_seccomp.NUMBERS.get(os.uname().machine, {}) else 7

    def add(self, ctx: int, action: int, number: int, arg: object) -> None:
        self.calls.append(f"add {number}")
        if self.fail_on == "add":
            raise OSError(errno.EINVAL, "bad rule")

    def load(self, ctx: int) -> None:
        self.calls.append("load")

    def release(self, ctx: int) -> None:
        self.calls.append("release")


def test_install_loads_then_releases_and_build_releases_on_error():
    lib = FakeSeccomp()
    lockdown_seccomp.install([lockdown_seccomp.Rule(("socket", "fork"), "errno", "r")], lib, "aarch64")  # type: ignore[arg-type]
    assert lib.calls == ["add 7", "add 7", "load", "release"]
    broken = FakeSeccomp(fail_on="add")
    with pytest.raises(OSError):
        lockdown_seccomp.install([lockdown_seccomp.Rule(("socket",), "errno", "r")], broken)  # type: ignore[arg-type]
    assert broken.calls == ["add 7", "release"]
    unknown = FakeSeccomp()
    with pytest.raises(lockdown_seccomp.PolicyError, match="unknown"):
        lockdown_seccomp.install([lockdown_seccomp.Rule(("socket", "unknown"), "errno", "r")], unknown, "aarch64")  # type: ignore[arg-type]
    assert unknown.calls == ["release"], "a rule's names are all resolved before any is added"


def test_libseccomp_errors_raise():
    lockdown_seccomp.check(0, "x")
    with pytest.raises(OSError, match="seccomp_load"):
        lockdown_seccomp.check(-errno.EINVAL, "seccomp_load")


# --- lockdown_paths ----------------------------------------------------------------------------------

MAPS = """\
aaaab0000000-aaaab0001000 r-xp 00000000 103:01 1 /usr/bin/python3.12
ffff80000000-ffff80001000 r-xp 00000000 103:01 2 /usr/lib/aarch64-linux-gnu/libc.so.6
ffff80001000-ffff80002000 r--p 00000000 103:01 2 /usr/lib/aarch64-linux-gnu/libc.so.6
ffff80002000-ffff80003000 r-xp 00000000 103:01 3 /usr/lib/python3.12/lib-dynload/_ctypes.cpython-312-aarch64-linux-gnu.so
ffff80003000-ffff80004000 rw-p 00000000 00:00 0
ffff80004000-ffff80005000 rw-p 00000000 00:00 0 [heap]
ffff80005000-ffff80006000 r--p 00000000 103:01 4 /usr/lib/locale/C.utf8/LC_CTYPE
"""


def test_library_dirs_come_from_mapped_shared_objects():
    assert lockdown_paths.mapped_files(MAPS)[0] == "/usr/bin/python3.12"
    assert lockdown_paths.library_dirs(MAPS) == ["/usr/lib/aarch64-linux-gnu", "/usr/lib/python3.12/lib-dynload"]


def test_python_paths_keep_existing_entries_only(tmp_path):
    assert lockdown_paths.python_paths(["", str(tmp_path), str(tmp_path / "missing.zip")]) == [str(tmp_path)]


def test_rules_give_the_job_dir_read_write_and_everything_else_read_only(tmp_path):
    rules = lockdown_paths.rules(str(tmp_path), [str(tmp_path / "lib"), "/usr/lib/python3.12"], MAPS)
    assert rules[0] == PathRule(str(tmp_path), READ_WRITE, required=True)
    rest = {r.path: r for r in rules[1:]}
    assert all(r.access == READ and not r.required for r in rest.values())
    assert "/usr/lib/aarch64-linux-gnu" in rest and "/etc/fonts" in rest and "/etc/mime.types" in rest
    assert not any(p in rest for p in ("/", "/etc", "/proc", "/tmp", "/home", "/run", "/dev"))
    assert len(rest) == len(rules) - 1


def test_the_current_maps_are_readable():
    assert "libc" in lockdown_paths.current_maps()


# --- lockdown ----------------------------------------------------------------------------------------


class FakeSystem:
    """A lockdown.System whose calls are recorded instead of made."""

    def __init__(self, *, parent: int = 99, tasks: int = 1, nnp: int = 1, seccomp: int = 2, fail: str = ""):
        self.log: list[str] = []
        self.parent, self.task_count, self.nnp, self.seccomp_mode, self.fail = parent, tasks, nnp, seccomp, fail

    def system(self) -> lockdown.System:
        return lockdown.System(
            prctl=self.prctl,
            setrlimit=lambda which, value: self.log.append(f"setrlimit {which} {value}"),
            getrlimit=lambda which: (0, 100) if which == resource.RLIMIT_NOFILE else (0, resource.RLIM_INFINITY),
            landlock=lambda: self.record("landlock", FakeKernel()),
            seccomp=lambda: self.record("seccomp", FakeSeccomp()),
            getppid=lambda: self.parent,
            tasks=lambda: ["1"] * self.task_count,
            close_fds=lambda keep: self.log.append(f"close_fds {keep}"),
            oom=lambda: self.log.append("oom"),
            make_socket=self.refused,
            list_root=self.refused,
        )

    def record(self, what: str, value: object) -> object:
        self.log.append(what)
        if self.fail == what:
            raise OSError(errno.ENOSYS, "Function not implemented")
        return value

    def prctl(self, option: int, value: int = 0) -> int:
        self.log.append(f"prctl {option} {value}")
        return {lockdown.PR_GET_NO_NEW_PRIVS: self.nnp, lockdown.PR_GET_SECCOMP: self.seccomp_mode}.get(option, 0)

    @staticmethod
    def refused() -> object:
        raise PermissionError(errno.EPERM, "denied")


def config(tmp_path: Path, fail_at: str = "") -> lockdown.Config:
    return lockdown.Config(str(tmp_path), 99, 5, 10, 1 << 30, 1 << 20, 64, fail_at)


def test_apply_runs_every_step_in_order(tmp_path):
    fake = FakeSystem()
    lockdown.apply(config(tmp_path), fake.system())
    assert fake.log[0] == f"prctl {lockdown.PR_SET_PDEATHSIG} {signal.SIGKILL}"
    order = [entry for entry in fake.log if entry in ("oom", "close_fds 5", "landlock", "seccomp")]
    assert order == ["oom", "close_fds 5", "landlock", "seccomp"]
    assert f"prctl {lockdown.PR_SET_NO_NEW_PRIVS} 1" in fake.log
    assert f"setrlimit {resource.RLIMIT_NOFILE} (64, 64)" in fake.log
    assert f"setrlimit {resource.RLIMIT_CORE} (0, 0)" in fake.log


@pytest.mark.parametrize("step", lockdown.STEPS)
def test_a_failing_step_stops_the_lockdown_there(tmp_path, step):
    fake = FakeSystem()
    with pytest.raises(lockdown.LockdownError) as caught:
        lockdown.apply(config(tmp_path, fail_at=step), fake.system())
    assert caught.value.step == step
    if step == "seccomp":
        assert "landlock" in fake.log and "seccomp" not in fake.log
    if step == "landlock":
        assert "landlock" not in fake.log and "seccomp" not in fake.log


@pytest.mark.parametrize(
    ("fake", "step", "reason"),
    [
        (FakeSystem(parent=1), "parent", "is gone"),
        (FakeSystem(tasks=2), "threads", "2 threads"),
        (FakeSystem(fail="landlock"), "landlock", "Function not implemented"),
        (FakeSystem(fail="seccomp"), "seccomp", "Function not implemented"),
        (FakeSystem(nnp=0), "verify", "no_new_privs"),
        (FakeSystem(seccomp=0), "verify", "no seccomp filter"),
    ],
)
def test_real_failures_name_their_step(tmp_path, fake, step, reason):
    with pytest.raises(lockdown.LockdownError) as caught:
        lockdown.apply(config(tmp_path), fake.system())
    assert caught.value.step == step and reason in caught.value.reason


def test_verify_catches_a_socket_or_a_readable_root():
    fake = FakeSystem()
    with pytest.raises(lockdown.LockdownError, match="socket"):
        lockdown.verify(lockdown.System(prctl=fake.prctl, make_socket=lambda: object(), list_root=fake.refused))
    with pytest.raises(lockdown.LockdownError, match="root directory"):
        lockdown.verify(lockdown.System(prctl=fake.prctl, make_socket=fake.refused, list_root=lambda: ["etc"]))


def test_limits_never_ask_for_more_than_the_hard_limit():
    assert lockdown.capped(64, resource.RLIM_INFINITY) == 64
    assert lockdown.capped(64, 10) == 10
    values = dict(lockdown.limit_values(lockdown.Config("/x", 1, 3, 7, 100, 200, 300)))
    assert values == {resource.RLIMIT_CORE: 0, resource.RLIMIT_CPU: 7, resource.RLIMIT_AS: 100,
                      resource.RLIMIT_FSIZE: 200, resource.RLIMIT_NOFILE: 300}


def test_describe_and_denied():
    assert lockdown.describe(OSError(errno.ENOSYS, "Function not implemented")) == "Function not implemented"
    assert lockdown.describe(ValueError("odd")) == "ValueError: odd"
    closed = []

    class Thing:
        def close(self):
            closed.append(True)

    assert not lockdown.denied(Thing) and closed == [True]
    assert not lockdown.denied(lambda: None)


def test_the_real_helpers_read_this_process(tmp_path):
    assert lockdown.System().tasks()
    lockdown.write_text(str(tmp_path / "f"), "1000")
    assert (tmp_path / "f").read_text() == "1000"
    with pytest.raises(OSError):
        lockdown.prctl(-1)
    assert lockdown.prctl(lockdown.PR_GET_SECCOMP) == 0


# --- worker ------------------------------------------------------------------------------------------


def job_dir_for(converter: str, inputs: dict[str, bytes], params: dict) -> str:
    job_dir = sandbox_job.make_dir()
    sandbox_job.fill(job_dir, sandbox_protocol.encode_request(converter, params, list(inputs)), inputs)
    return job_dir


def serve_in_process(argv: list[str], lock=lambda config: None) -> tuple[int, dict, dict]:
    read_end, write_end = os.pipe()
    try:
        code = worker.serve(argv, write_end, lock)
    finally:
        os.close(write_end)
    with os.fdopen(read_end, "rb") as f:
        header, files = sandbox_protocol.decode_frame(f.read())
    return code, header, files


def argv_for(job_dir: str) -> list[str]:
    return sandbox_job.command(job_dir, cpu_s=5, memory_bytes=1 << 30, file_bytes=1 << 20, open_files=64)[5:]


def test_the_worker_runs_a_converter_and_frames_its_result():
    job_dir = job_dir_for("selftest.echo", {"a.bin": b"\x00abc"}, {"x": 1})
    try:
        code, header, files = serve_in_process(argv_for(job_dir))
    finally:
        sandbox_job.remove(job_dir)
    assert code == 0 and header["status"] == "ok" and files == {"a.bin": b"\x00abc"}
    assert header["data"]["params"] == {"x": 1} and header["data"]["cwd"] == os.getcwd()


@pytest.mark.parametrize(
    ("converter", "params", "status"),
    [
        ("selftest.refuse", {"message": "Page 9 does not exist."}, "conversion_error"),
        ("selftest.break_down", {"message": "secret"}, "converter_failed"),
        ("selftest.wrong_result", {"value": "text"}, "converter_failed"),
        ("selftest.no_such_function", {}, "bad_converter"),
        ("selftest.ConversionError", {}, "bad_converter"),
        ("selftest.socket", {}, "bad_converter"),
        ("selftest._private", {}, "bad_converter"),
        ("no_such_module.f", {}, "bad_converter"),
        ("worker.main", {}, "bad_converter"),
    ],
)
def test_the_worker_reports_each_failure_as_a_status(converter, params, status):
    job_dir = job_dir_for("selftest.noop", {}, {})
    request = json.dumps({"converter": converter, "params": params, "inputs": []}).encode()
    Path(job_dir, "request.json").write_bytes(request)
    try:
        code, header, _ = serve_in_process(argv_for(job_dir))
    finally:
        sandbox_job.remove(job_dir)
    assert code == 0 and header["status"] == status
    assert "secret" not in json.dumps(header)


def test_the_worker_reports_a_failed_lockdown_and_reads_nothing(tmp_path):
    def lock(config):
        raise lockdown.LockdownError("landlock", "no Landlock")

    code, header, _ = serve_in_process(argv_for(str(tmp_path / "never-created")), lock)
    assert code == 3 and header == {"status": "unavailable", "step": "landlock", "reason": "no Landlock", "files": []}
    for argv in (["--job-dir", "x"], ["--job-dir"], [*argv_for("x")[:-1], "many"]):
        code, header, _ = serve_in_process(argv)
        assert code == 3 and header["step"] == "arguments"
    config = worker.parse_config([*argv_for("/j"), "--fail-at", "seccomp"], 9)
    assert config == lockdown.Config("/j", os.getpid(), 9, 5, 1 << 30, 1 << 20, 64, "seccomp")


def test_failure_statuses():
    assert worker.failure(MemoryError()) == {"status": "memory"}
    assert worker.failure(OSError(errno.EFBIG, "File too large")) == {"status": "file_size"}
    assert worker.failure(ConversionError("x" * 5000))["message"] == "x" * sandbox_protocol.MAX_MESSAGE
    failed = worker.failure(PermissionError(errno.EACCES, "Permission denied", "/secret/path"))
    assert failed["error"] == "PermissionError [EACCES]" and "/secret/path" not in json.dumps(failed)
    assert worker.error_type(ProtocolError("x")) == "ubique_hub.documents.sandbox_protocol.ProtocolError"


def test_success_checks_the_result():
    assert worker.success(Converted({"a": 1}, {"f": b"x"})) == ({"status": "ok", "data": {"a": 1}}, {"f": b"x"})
    for bad in ("text", Converted(object()), Converted(None, {"../f": b"x"}), Converted(None, {"f": "text"})):
        with pytest.raises(worker.BadResult):
            worker.success(bad)


def test_frames_are_code_locations_only():
    try:
        selftest.break_down({}, {"message": "document text"})
    except ValueError as e:
        lines = worker.frames(e)
    assert lines[-1].endswith("in break_down") and "selftest.py" in lines[-1]
    assert not any("document text" in line for line in lines)


def test_write_all_writes_everything():
    read_end, write_end = os.pipe()
    worker.write_all(write_end, b"x" * 1000)
    os.close(write_end)
    assert os.read(read_end, 2000) == b"x" * 1000
    os.close(read_end)


# --- sandbox_job -------------------------------------------------------------------------------------


def test_job_dirs_are_private_and_hold_the_request_and_inputs():
    job_dir = job_dir_for("selftest.echo", {"a": b"1", "b": b""}, {})
    try:
        assert stat.S_IMODE(os.stat(job_dir).st_mode) == 0o700
        assert sorted(os.listdir(job_dir)) == ["cache", "in", "request.json", "tmp"]
        assert Path(job_dir, "in", "a").read_bytes() == b"1"
        assert Path(job_dir).name.startswith(sandbox_job.PREFIX)
    finally:
        sandbox_job.remove(job_dir)
    assert not os.path.exists(job_dir)


def test_remove_deletes_locked_directories_and_never_follows_links(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    job_dir = Path(sandbox_job.make_dir())
    (job_dir / "locked" / "inner").mkdir(parents=True)
    (job_dir / "locked" / "inner" / "f").write_text("x")
    (job_dir / "link").symlink_to(outside)
    (job_dir / "locked" / "inner").chmod(0)
    (job_dir / "locked").chmod(0)
    sandbox_job.remove(str(job_dir))
    assert not job_dir.exists()
    assert (outside / "keep").read_text() == "keep"


def test_the_worker_environment_is_built_from_nothing(monkeypatch):
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", "/run/credentials/ubique-hub.service")
    monkeypatch.setenv("STATE_DIRECTORY", "/var/lib/ubique-hub")
    env = sandbox_job.environment("/tmp/ubique-job-x")
    assert env["HOME"] == "/tmp/ubique-job-x" and env["TMPDIR"] == "/tmp/ubique-job-x/tmp"
    assert set(env) == {"PATH", "HOME", "TMPDIR", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "LANG",
                        "LC_ALL", "TZ", "MALLOC_ARENA_MAX"}


def test_the_worker_command_is_this_interpreter_isolated():
    argv = sandbox_job.command("/j", cpu_s=3, memory_bytes=4, file_bytes=5, open_files=6, fail_at="seccomp")
    assert argv[:5] == [sys.executable, "-I", "-B", "-m", "ubique_hub.documents.worker"]
    assert argv[argv.index("--parent") + 1] == str(os.getpid())
    assert argv[-2:] == ["--fail-at", "seccomp"]
    assert "--fail-at" not in sandbox_job.command("/j", cpu_s=3, memory_bytes=4, file_bytes=5, open_files=6)


# --- sandbox_process ---------------------------------------------------------------------------------


def run_process(code: str, **kw) -> Finished:
    options = {"cwd": "/", "env": {}, "timeout_s": 10.0, "output_cap": 1000, "stderr_cap": 10} | kw
    return asyncio.run(sandbox_process.run([sys.executable, "-c", code], **options))


def test_a_process_is_read_to_the_end():
    finished = run_process("import sys; sys.stdout.write('out'); sys.stderr.write('e' * 50); sys.exit(4)")
    assert finished == Finished(4, b"out", b"e" * 10)


def test_a_process_over_its_deadline_or_cap_is_killed():
    started = time.monotonic()
    finished = run_process("import time; time.sleep(30)", timeout_s=0.5)
    assert finished.timed_out and finished.returncode == -signal.SIGKILL
    assert time.monotonic() - started < 5
    finished = run_process("import sys, time; sys.stdout.write('x' * 5000); sys.stdout.flush(); time.sleep(30)")
    assert finished.overflow and finished.returncode == -signal.SIGKILL


def test_a_process_stopped_by_its_caller_is_killed():
    async def stop_soon() -> Finished:
        stop = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_later(0.3, stop.set_result, None)
        return await sandbox_process.run([sys.executable, "-c", "import time; time.sleep(30)"], cwd="/", env={},
                                         timeout_s=10.0, output_cap=10, stderr_cap=10, stop=stop)

    started = time.monotonic()
    finished = asyncio.run(stop_soon())
    assert finished.stopped and not finished.timed_out and finished.returncode == -signal.SIGKILL
    assert time.monotonic() - started < 5


def test_kill_group_leaves_a_finished_process_alone():
    class Done:
        def get_returncode(self) -> int:
            return 0

        def get_pid(self) -> int:
            return 1  # init's group: signalling it would fail with EPERM

    sandbox_process.kill_group(Done())  # type: ignore[arg-type]


def test_the_worker_protocol_keeps_the_result_up_to_its_cap_and_a_tail_of_stderr():
    async def feed() -> None:
        worker = sandbox_process.Worker(10, 4)
        worker.pipe_data_received(1, b"12345")
        worker.pipe_data_received(2, b"abcdef")
        worker.pipe_data_received(1, b"67890")
        assert (bytes(worker.output), worker.tail, worker.overflow.done()) == (b"1234567890", b"cdef", False)
        worker.pipe_data_received(1, b"x")
        assert (bytes(worker.output), worker.overflow.done()) == (b"", True)
        worker.pipe_data_received(1, b"dropped")
        worker.pipe_data_received(2, b"gh")
        assert (bytes(worker.output), worker.tail, worker.closed.done()) == (b"", b"efgh", False)
        worker.connection_lost(None)
        assert worker.closed.done()

    asyncio.run(feed())


def test_reap_stops_waiting_after_its_bound_and_closes_the_pipes(monkeypatch, caplog):
    monkeypatch.setattr(sandbox_process, "REAP_S", 0.05)

    class Stuck:
        closes = 0

        def get_pid(self) -> int:
            return 4242

        def close(self) -> None:
            self.closes += 1

    async def reap() -> tuple[Stuck, float]:
        transport, started = Stuck(), time.monotonic()
        await sandbox_process.reap(transport, sandbox_process.Worker(1, 1))  # type: ignore[arg-type]
        return transport, time.monotonic() - started

    transport, elapsed = asyncio.run(reap())
    assert transport.closes == 1 and elapsed < 1.0
    assert "document worker 4242 had not ended 0.05 s after SIGKILL" in caplog.text


def test_clean_up_stops_waiting_for_a_slow_removal_after_its_bound(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(sandbox, "CLEANUP_S", 0.05)
    remove = sandbox_job.remove

    def slow_remove(path: str) -> None:
        time.sleep(0.5)
        remove(path)

    monkeypatch.setattr(sandbox_job, "remove", slow_remove)
    job_dir = tmp_path / "job"
    job_dir.mkdir()

    async def clean_up() -> float:
        filled = asyncio.get_running_loop().create_future()
        filled.set_result(None)
        started = time.monotonic()
        await sandbox.clean_up(filled, str(job_dir))
        return time.monotonic() - started

    assert asyncio.run(clean_up()) < 0.4
    assert "still being removed after 0.05 s" in caplog.text
    assert not job_dir.exists()  # the thread finished it (asyncio.run waits for its threads)


# --- sandbox: outcomes -------------------------------------------------------------------------------

JOB = Job("selftest.echo", 60.0, Limits())


def outcome_of(header: dict | None = None, *, returncode: int | None = 0, **flags):
    stdout = sandbox_protocol.encode_frame(header) if header else b""
    return sandbox.interpret(Finished(returncode, stdout, b"tail", **flags), JOB)


def test_ok_frames_become_converted():
    assert outcome_of({"status": "ok", "data": {"a": 1}}) == Converted({"a": 1}, {})


@pytest.mark.parametrize(
    ("header", "flags", "error", "words"),
    [
        (None, {"timed_out": True}, SandboxTimeout, "took too long to convert"),
        (None, {"overflow": True}, SandboxLimit, "more than 32 MiB"),
        ({"status": "conversion_error", "message": "Sheet 'X' does not exist."}, {}, ConversionError, "Sheet 'X' does not exist."),
        ({"status": "unavailable", "step": "landlock", "reason": "no"}, {"returncode": 3}, SandboxUnavailable, "not available (lockdown step landlock: no)"),
        ({"status": "unavailable", "step": "landlock", "reason": "no"}, {}, SandboxCrashed, "without a result"),
        ({"status": "ok", "data": 1}, {"returncode": -signal.SIGKILL}, SandboxCrashed, "too much CPU time or memory"),
        ({"status": "ok", "data": 1}, {"returncode": 1}, SandboxCrashed, "without a result"),
        ({"status": "ok", "data": 1}, {"returncode": 3}, SandboxCrashed, "without a result"),
        ({"status": "conversion_error", "message": "m"}, {"returncode": -signal.SIGSEGV}, SandboxCrashed, "crashed (SIGSEGV)"),
        ({"status": "ok", "data": 1}, {"returncode": None}, SandboxCrashed, "without a result"),
        ({"status": "converter_failed", "error": "ValueError", "frames": ["a.py:1 in f"]}, {}, ConverterFailed, "failed on it unexpectedly"),
        ({"status": "memory"}, {}, SandboxLimit, "768 MiB"),
        ({"status": "file_size"}, {}, SandboxLimit, "256 MiB"),
        ({"status": "surprise"}, {}, SandboxCrashed, "without a result"),
        (None, {"returncode": -signal.SIGSYS}, SandboxCrashed, "forbidden operation"),
        (None, {"returncode": -signal.SIGKILL}, SandboxCrashed, "too much CPU time or memory"),
        (None, {"returncode": -signal.SIGXCPU}, SandboxCrashed, "too much CPU time or memory"),
        (None, {"returncode": -signal.SIGSEGV}, SandboxCrashed, "crashed (SIGSEGV)"),
        (None, {"returncode": -99}, SandboxCrashed, "crashed (signal 99)"),
        (None, {"returncode": 1}, SandboxCrashed, "without a result"),
    ],
)
def test_every_outcome_has_its_error(header, flags, error, words):
    with pytest.raises(error) as caught:
        outcome_of(header, **flags)
    assert words in str(caught.value)
    if isinstance(caught.value, SandboxCrashed | SandboxLimit | SandboxTimeout):
        assert caught.value.worker_stderr == b"tail"


def test_a_refused_converter_is_a_hub_bug():
    with pytest.raises(ValueError, match="refused converter"):
        outcome_of({"status": "bad_converter", "message": "no"})


def test_converter_failures_are_logged_bounded(caplog):
    frames = [f"/x/{i}.py:{i} in f{i}" + "y" * 1000 for i in range(40)]
    with pytest.raises(ConverterFailed):
        outcome_of({"status": "converter_failed", "error": "KeyError", "frames": frames})
    assert "KeyError" in caplog.text and "f39" in caplog.text and "f14y" not in caplog.text and "f15y" in caplog.text
    assert len(caplog.text) < 26 * sandbox.MAX_LOGGED


LINE_SEPARATOR = chr(0x2028)
HOSTILE = "line one\nFAKE LOG LINE\r\x1b[31mred\x00" + LINE_SEPARATOR + "z" * 5000
ESCAPED = "\\nFAKE LOG LINE\\r\\x1b[31mred\\x00\\" + "u2028"


@pytest.mark.parametrize(
    ("header", "returncode"),
    [
        ({"status": "converter_failed", "error": HOSTILE, "frames": [HOSTILE, HOSTILE]}, 0),
        ({"status": "unavailable", "step": HOSTILE, "reason": HOSTILE}, 3),
        ({"status": HOSTILE}, 0),
    ],
)
def test_worker_text_is_logged_as_one_short_printable_line(caplog, header, returncode):
    with pytest.raises(SandboxError) as caught:
        outcome_of(header, returncode=returncode)
    messages = [r.getMessage() for r in caplog.records]
    assert messages and all(m.isprintable() for m in messages), messages
    assert all(len(m) < 30 * sandbox.MAX_LOGGED for m in messages)
    assert all(ESCAPED[:12] in m for m in messages)
    assert str(caught.value).isprintable() and len(str(caught.value)) < 1000


def test_a_refused_converter_message_is_one_short_line():
    with pytest.raises(ValueError) as caught:
        outcome_of({"status": "bad_converter", "message": HOSTILE})
    assert str(caught.value).isprintable() and len(str(caught.value)) < 400


def test_a_conversion_error_message_keeps_its_lines_but_nothing_else_unprintable():
    with pytest.raises(ConversionError) as caught:
        outcome_of({"status": "conversion_error", "message": "Sheets:\n\tQ1\x1b[2J" + "z" * 5000})
    assert str(caught.value) == ("Sheets:\n\tQ1\\x1b[2J" + "z" * 5000)[: sandbox_protocol.MAX_MESSAGE]


def test_printable_cuts_and_escapes():
    assert sandbox.printable(HOSTILE, 1000).startswith("line one" + ESCAPED + "zzz")
    assert sandbox.printable("a\nb", 10, keep="\n") == "a\nb"
    assert sandbox.printable("\x1b" * 10, 5) == "\\x1b\\"
    assert sandbox.printable("é✓ ok", 5) == "é✓ ok"


def test_prepare_checks_before_any_process():
    with pytest.raises(ValueError, match="not a converter name"):
        sandbox.prepare("sandbox.run_job", {}, {}, Limits())
    with pytest.raises(ValueError, match="plain names"):
        sandbox.prepare("selftest.echo", {"../x": b""}, {}, Limits())
    with pytest.raises(ValueError, match="plain names"):
        sandbox.prepare("selftest.echo", {"x": "text"}, {}, Limits())  # type: ignore[dict-item]
    with pytest.raises(SandboxLimit, match="limit is 0 MiB"):
        sandbox.prepare("selftest.echo", {"x": b"12"}, {}, Limits(input_bytes=1))
    with pytest.raises(ValueError, match="JSON"):
        sandbox.prepare("selftest.echo", {}, {"x": {1, 2}}, Limits())


def test_job_slots_count_and_wait():
    slots = sandbox.JobSlots(1)
    assert slots.try_take() and not slots.try_take()
    assert asyncio.run(slots.take(deadline=time.monotonic() + 0.1)) is False
    slots.give_back()
    assert asyncio.run(slots.take(deadline=time.monotonic())) is True


def test_busy_message_is_for_claude():
    assert "busy" in str(SandboxBusy(sandbox.BUSY))


# --- selftest helpers run outside the sandbox --------------------------------------------------------


def test_attempt_names_the_failure():
    assert selftest.attempt(lambda: None) == "ok"
    assert selftest.attempt(lambda: open("/nonexistent/x")) == "ENOENT"
    assert selftest.attempt(lambda: 1 / 0) == "ZeroDivisionError"
    assert selftest.attempt(lambda: (_ for _ in ()).throw(OSError("no errno"))) == "OSError"


def test_wait_for_and_red_pixels(tmp_path):
    (tmp_path / "there").write_text("")
    assert selftest.wait_for(str(tmp_path / "there"), 0)
    assert not selftest.wait_for(str(tmp_path / "not-there"), 0.05)
    assert selftest.red_pixels([(5, (200, 10, 10)), (7, (10, 10, 10)), (2, (200, 200, 200))]) == 5


def test_open_descriptors_are_found(tmp_path):
    fd = os.open(tmp_path / "f", os.O_CREAT | os.O_RDWR)
    try:
        assert fd in selftest.open_fds(fd + 1) and selftest.is_open(fd)
    finally:
        os.close(fd)
    assert not selftest.is_open(fd)
    assert set(selftest.limits()) == {"RLIMIT_CPU", "RLIMIT_AS", "RLIMIT_FSIZE", "RLIMIT_NOFILE", "RLIMIT_CORE"}


def test_widen_pipes_widens_only_pipes_above_stderr(tmp_path):
    first, second = os.pipe(), os.pipe()
    try:
        with open(tmp_path / "f", "wb") as f:
            selftest.widen_pipes([2, *first, f.fileno()], 1 << 20)
            selftest.widen_pipes(list(second), 0)
        assert fcntl.fcntl(first[1], fcntl.F_GETPIPE_SZ) == 1 << 20
        assert fcntl.fcntl(second[1], fcntl.F_GETPIPE_SZ) < 1 << 20
    finally:
        for fd in (*first, *second):
            os.close(fd)


def test_a_forged_frame_is_a_frame_with_the_header_as_given():
    header, files = sandbox_protocol.decode_frame(selftest.forged_frame('{"status": "ok", "files": []}', 3))
    assert header == {"status": "ok", "files": []} and files == {}
    assert selftest.forged_frame("{}", 2)[4:] == (4).to_bytes(4, "big") + b"{}  "


def test_simple_converters_in_process():
    assert selftest.noop({}, {}) == Converted()
    with pytest.raises(ConversionError, match="no"):
        selftest.refuse({}, {"message": "no"})
