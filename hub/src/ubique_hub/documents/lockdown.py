"""The worker's lockdown, applied in order before it reads its request or imports a converter.

parent        die with the hub (PR_SET_PDEATHSIG), and stop if the hub is already gone
oom           oom_score_adj 1000: when the hub's unit runs out of memory, the kernel kills a worker first
threads       one thread only: Landlock and seccomp apply to the calling thread and what it creates
fds           close every inherited descriptor except stdin/stdout/stderr and the result pipe
rlimits       CPU time, address space, file size, open files, no core dumps (soft = hard)
no_new_privs  PR_SET_NO_NEW_PRIVS, required by both of the next two
landlock      files, TCP, abstract sockets, signals (lockdown_landlock, lockdown_paths)
seccomp       system calls (lockdown_seccomp)
verify        prove it took: no_new_privs and seccomp are on, a socket cannot be made, / cannot be read

Any failure raises LockdownError naming the step; the worker then reports the sandbox as not available
and exits without reading its input. There is no way to skip a step. `fail_at` (tests only) makes a step
fail before it runs, which can only stop a job, never let one through.
"""

import ctypes
import os
import resource
import signal
import socket
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from ubique_hub.documents import lockdown_landlock, lockdown_paths, lockdown_seccomp

STEPS = ("parent", "oom", "threads", "fds", "rlimits", "no_new_privs", "landlock", "seccomp", "verify")

PR_SET_PDEATHSIG = 1
PR_GET_SECCOMP = 21
PR_SET_NO_NEW_PRIVS = 38
PR_GET_NO_NEW_PRIVS = 39
SECCOMP_MODE_FILTER = 2


@dataclass(frozen=True)
class Config:
    job_dir: str
    parent_pid: int
    result_fd: int
    cpu_s: int
    memory_bytes: int
    file_bytes: int
    open_files: int
    fail_at: str = ""


class LockdownError(Exception):
    def __init__(self, step: str, reason: str):
        super().__init__(f"{step}: {reason}")
        self.step = step
        self.reason = reason


def prctl(option: int, value: int = 0) -> int:
    libc = ctypes.CDLL(None, use_errno=True)
    result = libc.prctl(ctypes.c_int(option), ctypes.c_ulong(value), ctypes.c_ulong(0), ctypes.c_ulong(0), ctypes.c_ulong(0))
    if result < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return result


@dataclass(frozen=True)
class System:
    """The calls that change the process, so tests can run the steps in-process with fakes."""

    prctl: Callable[..., int] = prctl
    setrlimit: Callable[[int, tuple[int, int]], None] = resource.setrlimit
    getrlimit: Callable[[int], tuple[int, int]] = resource.getrlimit
    landlock: Callable[[], lockdown_landlock.Kernel] = lockdown_landlock.Syscalls
    seccomp: Callable[[], lockdown_seccomp.Libseccomp] = lockdown_seccomp.Libseccomp
    getppid: Callable[[], int] = os.getppid
    tasks: Callable[[], list[str]] = lambda: os.listdir("/proc/self/task")
    close_fds: Callable[[int], None] = lambda keep: close_inherited(keep)
    oom: Callable[[], None] = lambda: write_text("/proc/self/oom_score_adj", "1000")
    make_socket: Callable[[], object] = socket.socket
    list_root: Callable[[], object] = lambda: os.listdir("/")


def apply(config: Config, system: System = System()) -> None:
    for step, action in steps(config, system):
        run_step(step, action, config.fail_at)


def steps(config: Config, system: System) -> list[tuple[str, Callable[[], None]]]:
    return [
        ("parent", lambda: die_with_parent(config.parent_pid, system)),
        ("oom", system.oom),
        ("threads", lambda: single_thread(system)),
        ("fds", lambda: system.close_fds(config.result_fd)),
        ("rlimits", lambda: set_limits(config, system)),
        ("no_new_privs", lambda: no_new_privs(system)),
        ("landlock", lambda: lockdown_landlock.restrict(path_rules(config), system.landlock())),
        ("seccomp", lambda: lockdown_seccomp.install(lockdown_seccomp.POLICY, system.seccomp())),
        ("verify", lambda: verify(system)),
    ]


def run_step(step: str, action: Callable[[], None], fail_at: str) -> None:
    if step == fail_at:
        raise LockdownError(step, "made to fail on purpose (fail_at)")
    try:
        action()
    except LockdownError:
        raise
    except Exception as e:
        raise LockdownError(step, describe(e)) from e


def describe(error: Exception) -> str:
    """A short reason: the OS error text, or the exception's type and message."""
    if isinstance(error, OSError) and error.strerror:
        return error.strerror
    return f"{type(error).__name__}: {error}"


def die_with_parent(parent_pid: int, system: System) -> None:
    system.prctl(PR_SET_PDEATHSIG, signal.SIGKILL)
    if system.getppid() != parent_pid:
        raise LockdownError("parent", "the hub process that started this worker is gone")


def single_thread(system: System) -> None:
    count = len(system.tasks())
    if count != 1:
        raise LockdownError("threads", f"the worker has {count} threads before its lockdown; it must have one")


def write_text(path: str, text: str) -> None:
    with open(path, "w") as f:
        f.write(text)


def close_inherited(keep: int) -> None:
    os.closerange(3, keep)
    os.closerange(keep + 1, os.sysconf("SC_OPEN_MAX"))


def limit_values(config: Config) -> list[tuple[int, int]]:
    return [
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_CPU, config.cpu_s),
        (resource.RLIMIT_AS, config.memory_bytes),
        (resource.RLIMIT_FSIZE, config.file_bytes),
        (resource.RLIMIT_NOFILE, config.open_files),
    ]


def capped(value: int, hard: int) -> int:
    """value, but never above an existing hard limit (which an unprivileged process cannot raise)."""
    return value if hard == resource.RLIM_INFINITY else min(value, hard)


def set_limits(config: Config, system: System) -> None:
    for which, value in limit_values(config):
        value = capped(value, system.getrlimit(which)[1])
        system.setrlimit(which, (value, value))


def no_new_privs(system: System) -> None:
    system.prctl(PR_SET_NO_NEW_PRIVS, 1)


def path_rules(config: Config) -> list[lockdown_landlock.PathRule]:
    return lockdown_paths.rules(config.job_dir, sys.path, lockdown_paths.current_maps())


def verify(system: System) -> None:
    checks: Sequence[tuple[bool, str]] = (
        (system.prctl(PR_GET_NO_NEW_PRIVS) == 1, "no_new_privs is not set"),
        (system.prctl(PR_GET_SECCOMP) == SECCOMP_MODE_FILTER, "no seccomp filter is in place"),
        (denied(system.make_socket), "a socket could still be created"),
        (denied(system.list_root), "the root directory could still be read"),
    )
    for ok, problem in checks:
        if not ok:
            raise LockdownError("verify", problem)


def denied(action: Callable[[], object]) -> bool:
    """True when action fails with PermissionError (Landlock's EACCES or seccomp's EPERM)."""
    try:
        result = action()
    except PermissionError:
        return True
    close = getattr(result, "close", None)
    if close:
        close()
    return False
