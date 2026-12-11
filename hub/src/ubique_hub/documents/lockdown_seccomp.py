"""seccomp through libseccomp.so.2 (ctypes): the system calls the worker may not make.

The filter allows by default and lists what is denied; Landlock (lockdown_landlock) denies files, TCP and
signals on top. Landlock cannot restrict "chdir, stat, flock, chmod, chown, setxattr, utime, fcntl, access"
(the warning in linux/landlock.h, Linux 7.0), and the worker runs as the hub's user, so the metadata of
every file that user owns is in its reach: the entries below deny what of that a conversion never needs.
Each entry says why and how it is denied:

- errno: the call fails with an error code. For calls a well-meaning library may try (open a socket to
  fetch a URL, run a helper program, start a process), so the converter gets an ordinary Python error.
- kill: the whole worker dies at once with SIGSYS. For calls no converter has a reason to make, which
  only an exploit would: it gets no second try, and the hub reports the worker as stopped by the sandbox.

Calls from another architecture (a 32-bit ABI) kill the worker as well.

A name in the policy must be enforced or the lockdown fails. libseccomp gives the number of the names it
knows; NUMBERS gives the others for this machine (libseccomp 2.5.5 predates them), and ABSENT lists the
names this machine has no such call for (arm64 has no fork, chmod or utime: glibc uses clone, fchmodat and
utimensat). Any other name stops the worker before it reads its input.
"""

import ctypes
import errno
import os
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

ACT_ALLOW = 0x7FFF0000
ACT_KILL_PROCESS = 0x80000000
ACT_ERRNO = 0x00050000
ATTR_ACT_BADARCH = 2
CMP_NE = 1
CMP_MASKED_EQ = 7
CLONE_THREAD = 0x00010000
FS_IOC_SETFLAGS = 0x40086602
FS_IOC_FSSETXATTR = 0x401C5820
F_SETLEASE = 1024
F_NOTIFY = 1026

NUMBERS: dict[str, dict[str, int]] = {
    "aarch64": {
        "statmount": 457,
        "listmount": 458,
        "setxattrat": 463,
        "getxattrat": 464,
        "listxattrat": 465,
        "removexattrat": 466,
        "open_tree_attr": 467,
        "file_getattr": 468,
        "file_setattr": 469,
    },
}
"""System call numbers libseccomp may not know, per machine (os.uname().machine), from asm-generic/unistd.h
of the Linux 7.0 kernel headers. Each is proven by calling it in and outside a worker
(test_documents_sandbox_escape.py). A machine without an entry fails the lockdown on these names until its
numbers are added and proven there."""

ABSENT: dict[str, frozenset[str]] = {
    "aarch64": frozenset({"fork", "vfork", "chmod", "chown", "lchown", "utime", "utimes", "futimesat", "inotify_init"}),
}
"""Policy names that are no system call on this machine (libseccomp resolves them to a negative number)."""


@dataclass(frozen=True)
class Arg:
    """Match the rule only when argument index compares to value: op is CMP_NE (arg != a) or
    CMP_MASKED_EQ ((arg & a) == b)."""

    index: int
    op: int
    a: int
    b: int = 0


@dataclass(frozen=True)
class Rule:
    syscalls: tuple[str, ...]
    action: str
    """"errno" or "kill"."""
    reason: str
    code: int = errno.EPERM
    arg: Arg | None = None


class PolicyError(Exception):
    """A policy entry this machine cannot enforce."""


_OTHER_PID = Arg(0, CMP_NE, 0)


def command(value: int) -> Arg:
    """Match ioctl's or fcntl's command: the kernel reads only its low 32 bits, so the rule does too."""
    return Arg(1, CMP_MASKED_EQ, 0xFFFFFFFF, value)


POLICY: tuple[Rule, ...] = (
    Rule(("socket", "socketpair"), "errno", "No network and no local sockets of any family (TCP, UDP, unix, netlink); a library that tries to fetch a URL gets an error."),
    Rule(("execve", "execveat"), "errno", "Nothing in a conversion runs another program; probes such as ctypes.util.find_library fail softly."),
    Rule(("fork", "vfork"), "errno", "No child processes (these exist on x86_64; arm64 has only clone)."),
    Rule(("clone",), "errno", "No child processes, only threads: nothing can outlive the kill at the deadline, and a fork bomb cannot fill the hub unit's task limit.", arg=Arg(0, CMP_MASKED_EQ, CLONE_THREAD, 0)),
    Rule(("clone3",), "errno", "Its flags are in memory seccomp cannot read; ENOSYS makes glibc fall back to clone, which the rule above checks.", code=errno.ENOSYS),
    Rule(("setsid", "setpgid"), "errno", "The worker stays in the process group the hub kills."),
    Rule(("prlimit64",), "errno", "The worker may lower its own limits but never touch another process's (the same user could otherwise cripple the hub).", arg=_OTHER_PID),
    Rule(("sched_setaffinity", "sched_setscheduler", "sched_setparam", "sched_setattr"), "errno", "No scheduling changes to other processes of the same user.", arg=_OTHER_PID),
    Rule(("setpriority", "ioprio_set"), "errno", "PRIO_USER and IOPRIO_WHO_USER would reach every process of the user."),
    Rule(("shmget", "shmat", "shmctl", "semget", "semop", "semtimedop", "semctl", "msgget", "msgsnd", "msgrcv", "msgctl"), "errno", "System V IPC is shared with every process of the user; Landlock does not cover it."),
    Rule(("mq_open", "mq_unlink", "mq_timedsend", "mq_timedreceive", "mq_notify", "mq_getsetattr"), "errno", "POSIX message queues are shared the same way."),
    Rule(("pidfd_open", "pidfd_send_signal"), "errno", "No handles on, or signals to, other processes (the Landlock signal scope covers kill and tgkill)."),
    Rule(("syslog",), "errno", "No kernel log."),
    Rule(("chmod", "fchmod", "fchmodat", "fchmodat2"), "errno", "No mode changes: Landlock does not cover chmod, and the worker shares the hub's user, so it could open up the hub's own state files."),
    Rule(("chown", "lchown", "fchown", "fchownat"), "errno", "No owner or group changes (Landlock does not cover chown)."),
    Rule(("utime", "utimes", "futimesat", "utimensat"), "errno", "No timestamp changes (Landlock does not cover utime)."),
    Rule(("setxattr", "lsetxattr", "fsetxattr", "setxattrat", "removexattr", "lremovexattr", "fremovexattr", "removexattrat", "file_setattr"), "errno", "No extended attributes or inode flags set or removed (Landlock does not cover setxattr; file_setattr is FS_IOC_FSSETXATTR by path)."),
    Rule(("ioctl",), "errno", "No inode flags set through a descriptor (chattr).", arg=command(FS_IOC_SETFLAGS)),
    Rule(("ioctl",), "errno", "No inode attributes set through a descriptor (the descriptor form of file_setattr).", arg=command(FS_IOC_FSSETXATTR)),
    Rule(("getxattr", "lgetxattr", "fgetxattr", "getxattrat", "listxattr", "llistxattr", "flistxattr", "listxattrat", "file_getattr"), "errno", "No reading extended attributes or inode flags either: they work by path on files the worker cannot open, and can hold what an application recorded (a download's origin URL)."),
    Rule(("inotify_init", "inotify_init1", "inotify_add_watch", "fanotify_init", "fanotify_mark"), "errno", "No watching files: a watch needs no open, Landlock does not check it, and a watch on a directory reports the names created in it."),
    Rule(("fcntl",), "errno", "No directory notifications (dnotify), for the same reason.", arg=command(F_NOTIFY)),
    Rule(("fcntl",), "errno", "No leases: a lease on a file the user owns holds up every other process that opens it.", arg=command(F_SETLEASE)),
    Rule(("flock",), "errno", "flock takes an exclusive lock through a read-only descriptor, so it could block another process on a file the worker may only read. fcntl record locks stay: an exclusive one needs a descriptor open for writing, which only the job directory gives, and a shared one can only hold up a writer of a file the worker may read (the root-owned interpreter, libraries and fonts)."),
    Rule(("name_to_handle_at", "open_by_handle_at"), "errno", "No file handles: name_to_handle_at reaches any path without opening it, and open_by_handle_at opens a file past Landlock's path checks (it also needs CAP_DAC_READ_SEARCH, which the worker lacks)."),
    Rule(("statmount", "listmount"), "errno", "No mount table: Landlock keeps /proc/self/mountinfo shut, and these show the same."),
    Rule(("ptrace", "process_vm_readv", "process_vm_writev", "pidfd_getfd", "kcmp", "process_madvise", "process_mrelease", "migrate_pages", "move_pages"), "kill", "Reading, writing or steering another process's memory: only an exploit does this."),
    Rule(("mount", "umount2", "pivot_root", "chroot", "move_mount", "open_tree", "fsopen", "fsconfig", "fsmount", "fspick", "mount_setattr", "open_tree_attr", "unshare", "setns"), "kill", "Mounts and namespaces: a converter never needs them, and they are the usual way out of a sandbox."),
    Rule(("bpf", "perf_event_open", "userfaultfd", "io_uring_setup", "io_uring_enter", "io_uring_register"), "kill", "Large kernel attack surface used by exploits; io_uring would also run file and socket operations past this filter."),
    Rule(("keyctl", "add_key", "request_key"), "kill", "The user's kernel keyrings are shared with every process of the user."),
    Rule(("kexec_load", "kexec_file_load", "init_module", "finit_module", "delete_module", "reboot", "swapon", "swapoff", "acct", "quotactl", "quotactl_fd"), "kill", "System administration; never part of a conversion (they need privileges the worker lacks anyway)."),
)


def action_value(rule: Rule) -> int:
    return ACT_KILL_PROCESS if rule.action == "kill" else ACT_ERRNO | (rule.code & 0xFFFF)


class ArgCmp(ctypes.Structure):
    _fields_ = [("arg", ctypes.c_uint), ("op", ctypes.c_int), ("datum_a", ctypes.c_uint64), ("datum_b", ctypes.c_uint64)]


def arg_array(arg: Arg | None) -> tuple[int, object]:
    """(count, pointer) for seccomp_rule_add_array."""
    if arg is None:
        return 0, None
    return 1, (ArgCmp * 1)(ArgCmp(arg.index, arg.op, arg.a, arg.b))


class Libseccomp:
    """The few libseccomp calls the worker uses. Every call that fails raises OSError."""

    def __init__(self, name: str = "libseccomp.so.2") -> None:
        lib = ctypes.CDLL(name, use_errno=True)
        lib.seccomp_init.restype = ctypes.c_void_p
        lib.seccomp_init.argtypes = [ctypes.c_uint32]
        lib.seccomp_attr_set.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint32]
        lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
        lib.seccomp_rule_add_array.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint, ctypes.c_void_p]
        lib.seccomp_load.argtypes = [ctypes.c_void_p]
        lib.seccomp_export_bpf.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.seccomp_release.argtypes = [ctypes.c_void_p]
        self.lib = lib

    def new(self) -> int:
        ctx = self.lib.seccomp_init(ACT_ALLOW)
        if not ctx:
            raise OSError(errno.ENOMEM, "seccomp_init failed")
        check(self.lib.seccomp_attr_set(ctx, ATTR_ACT_BADARCH, ACT_KILL_PROCESS), "seccomp_attr_set")
        return ctx

    def resolve(self, name: str) -> int:
        return self.lib.seccomp_syscall_resolve_name(name.encode())

    def add(self, ctx: int, action: int, number: int, arg: Arg | None) -> None:
        count, args = arg_array(arg)
        check(self.lib.seccomp_rule_add_array(ctx, action, number, count, args), "seccomp_rule_add_array")

    def load(self, ctx: int) -> None:
        check(self.lib.seccomp_load(ctx), "seccomp_load")

    def export(self, ctx: int, fd: int) -> None:
        check(self.lib.seccomp_export_bpf(ctx, fd), "seccomp_export_bpf")

    def release(self, ctx: int) -> None:
        self.lib.seccomp_release(ctx)


def check(result: int, what: str) -> None:
    """libseccomp returns 0 or a negative errno."""
    if result < 0:
        raise OSError(-result, f"{what}: {os.strerror(-result)}")


def build(policy: Iterable[Rule], lib: Libseccomp, machine: str = "") -> int:
    """A filter context holding policy for machine (this one by default); the caller loads (or exports)
    and releases it. Raises PolicyError for a name it cannot enforce."""
    machine = machine or os.uname().machine
    ctx = lib.new()
    try:
        for rule in policy:
            add_rule(lib, ctx, rule, machine)
    except BaseException:
        lib.release(ctx)
        raise
    return ctx


def add_rule(lib: Libseccomp, ctx: int, rule: Rule, machine: str) -> None:
    for number in syscall_numbers(lib, rule.syscalls, machine):
        lib.add(ctx, action_value(rule), number, rule.arg)


def syscall_numbers(lib: Libseccomp, names: Sequence[str], machine: str) -> list[int]:
    """The numbers of names on machine, without the ones it does not have (ABSENT)."""
    return [n for n in (syscall_number(lib, name, machine) for name in names) if n is not None]


def syscall_number(lib: Libseccomp, name: str, machine: str) -> int | None:
    """name's number on machine: libseccomp's, else NUMBERS'; None when ABSENT says machine has no such
    call. Raises PolicyError for any other name, and when libseccomp and NUMBERS disagree."""
    known, listed = lib.resolve(name), NUMBERS.get(machine, {}).get(name)
    if known >= 0:
        return agreed(name, known, listed)
    if listed is not None:
        return listed
    if name in ABSENT.get(machine, frozenset()):
        return None
    raise PolicyError(
        f"libseccomp does not know the system call {name} on {machine}, and the policy neither numbers it "
        "(NUMBERS) nor marks it absent there (ABSENT)"
    )


def agreed(name: str, known: int, listed: int | None) -> int:
    if listed is not None and listed != known:
        raise PolicyError(f"libseccomp numbers {name} {known}, NUMBERS says {listed}")
    return known


def install(policy: Iterable[Rule], lib: Libseccomp, machine: str = "") -> None:
    """Load the filter into the calling thread. Irreversible; the process must have no_new_privs set."""
    ctx = build(policy, lib, machine)
    try:
        lib.load(ctx)
    finally:
        lib.release(ctx)
