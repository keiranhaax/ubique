"""Landlock through ctypes: the worker's filesystem, TCP and scope restrictions.

One ruleset handles every filesystem right the running kernel knows, TCP bind and connect, and the
abstract-unix-socket and signal scopes. Rules then grant read access beneath a few paths and read-write
access beneath the job directory. Everything else is denied: other files and directories, executing any
file (no rule grants EXECUTE), any TCP bind or connect (no port rule), connecting to an abstract unix
socket made outside the sandbox, and signalling or tracing any process outside it.

Requires Landlock ABI 6 (Linux 6.12) for the scopes. The kernel applies the ruleset to the calling thread
only, so the worker restricts itself while it has a single thread (lockdown.single_thread).
"""

import ctypes
import os
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from functools import reduce
from typing import Protocol

MIN_ABI = 6
"""ABI 4 brought the TCP rules, ABI 6 the abstract-socket and signal scopes."""

SYS_CREATE_RULESET = 444
SYS_ADD_RULE = 445
SYS_RESTRICT_SELF = 446
"""The Landlock system call numbers are the same on every architecture."""

CREATE_RULESET_VERSION = 1 << 0
RULE_PATH_BENEATH = 1

FS_EXECUTE = 1 << 0
FS_WRITE_FILE = 1 << 1
FS_READ_FILE = 1 << 2
FS_READ_DIR = 1 << 3
FS_REMOVE_DIR = 1 << 4
FS_REMOVE_FILE = 1 << 5
FS_MAKE_CHAR = 1 << 6
FS_MAKE_DIR = 1 << 7
FS_MAKE_REG = 1 << 8
FS_MAKE_SOCK = 1 << 9
FS_MAKE_FIFO = 1 << 10
FS_MAKE_BLOCK = 1 << 11
FS_MAKE_SYM = 1 << 12
FS_REFER = 1 << 13
FS_TRUNCATE = 1 << 14
FS_IOCTL_DEV = 1 << 15
FS_RESOLVE_UNIX = 1 << 16

FS_RIGHTS_BY_ABI: tuple[tuple[int, int], ...] = (
    (1, (1 << 13) - 1),
    (2, FS_REFER),
    (3, FS_TRUNCATE),
    (5, FS_IOCTL_DEV),
    (9, FS_RESOLVE_UNIX),
)
"""(first ABI, rights): every filesystem right is handled (denied unless a rule grants it) as soon as the
kernel knows it."""

FILE_RIGHTS = FS_EXECUTE | FS_WRITE_FILE | FS_READ_FILE | FS_TRUNCATE | FS_IOCTL_DEV
"""The only rights a rule on a file (not a directory) may carry."""

NET_BIND_TCP = 1 << 0
NET_CONNECT_TCP = 1 << 1
SCOPE_ABSTRACT_UNIX_SOCKET = 1 << 0
SCOPE_SIGNAL = 1 << 1

READ = FS_READ_FILE | FS_READ_DIR
"""Read files and list directories. No EXECUTE: nothing may be executed, and loading a shared library
needs only READ_FILE."""
READ_WRITE = READ | FS_WRITE_FILE | FS_REMOVE_DIR | FS_REMOVE_FILE | FS_MAKE_DIR | FS_MAKE_REG | FS_TRUNCATE | FS_REFER
"""The job directory: regular files and directories only (no devices, sockets, FIFOs or symlinks)."""


class LandlockUnavailable(Exception):
    """The kernel cannot give the sandbox what it needs."""


@dataclass(frozen=True)
class PathRule:
    path: str
    access: int
    required: bool = False
    """A required path that does not exist fails the lockdown; an optional one is skipped."""


class Kernel(Protocol):
    def abi(self) -> int: ...
    def create_ruleset(self, fs: int, net: int, scoped: int) -> int: ...
    def add_path_rule(self, ruleset_fd: int, access: int, path_fd: int) -> None: ...
    def restrict_self(self, ruleset_fd: int) -> None: ...


class RulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64), ("handled_access_net", ctypes.c_uint64), ("scoped", ctypes.c_uint64)]


class PathBeneathAttr(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


class Syscalls:
    """The real Landlock system calls, through libc's syscall()."""

    def __init__(self) -> None:
        self._syscall = ctypes.CDLL(None, use_errno=True).syscall
        self._syscall.restype = ctypes.c_long

    def _call(self, number: int, *args: object) -> int:
        result = self._syscall(ctypes.c_long(number), *args)
        if result < 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))
        return result

    def abi(self) -> int:
        return self._call(SYS_CREATE_RULESET, None, ctypes.c_size_t(0), ctypes.c_uint32(CREATE_RULESET_VERSION))

    def create_ruleset(self, fs: int, net: int, scoped: int) -> int:
        attr = RulesetAttr(fs, net, scoped)
        return self._call(SYS_CREATE_RULESET, ctypes.byref(attr), ctypes.c_size_t(ctypes.sizeof(attr)), ctypes.c_uint32(0))

    def add_path_rule(self, ruleset_fd: int, access: int, path_fd: int) -> None:
        attr = PathBeneathAttr(access, path_fd)
        self._call(SYS_ADD_RULE, ctypes.c_int(ruleset_fd), ctypes.c_int(RULE_PATH_BENEATH), ctypes.byref(attr), ctypes.c_uint32(0))

    def restrict_self(self, ruleset_fd: int) -> None:
        self._call(SYS_RESTRICT_SELF, ctypes.c_int(ruleset_fd), ctypes.c_uint32(0))


def handled_fs(abi: int) -> int:
    """Every filesystem right this ABI knows."""
    return reduce(lambda acc, entry: acc | entry[1] if entry[0] <= abi else acc, FS_RIGHTS_BY_ABI, 0)


def granted(access: int, handled: int, mode: int) -> int:
    """The rights a rule may grant on a file of this mode: only handled ones, and file rights for files."""
    rights = access & handled
    return rights if stat.S_ISDIR(mode) else rights & FILE_RIGHTS


def restrict(rules: Iterable[PathRule], kernel: Kernel) -> None:
    """Restrict the calling thread (and everything it later creates) to rules. Raises LandlockUnavailable
    or OSError when the kernel cannot."""
    abi = kernel.abi()
    if abi < MIN_ABI:
        raise LandlockUnavailable(f"the kernel has Landlock ABI {abi}; the sandbox needs ABI {MIN_ABI} or later")
    fs = handled_fs(abi)
    ruleset = kernel.create_ruleset(fs, NET_BIND_TCP | NET_CONNECT_TCP, SCOPE_ABSTRACT_UNIX_SOCKET | SCOPE_SIGNAL)
    try:
        for rule in rules:
            add_rule(kernel, ruleset, rule, fs)
        kernel.restrict_self(ruleset)
    finally:
        os.close(ruleset)


def add_rule(kernel: Kernel, ruleset: int, rule: PathRule, handled: int) -> None:
    fd = open_path(rule)
    if fd is None:
        return
    try:
        kernel.add_path_rule(ruleset, granted(rule.access, handled, os.fstat(fd).st_mode), fd)
    finally:
        os.close(fd)


def open_path(rule: PathRule) -> int | None:
    """An O_PATH descriptor for the rule's path (symlinks followed), or None for a missing optional path."""
    try:
        return os.open(rule.path, os.O_PATH | os.O_CLOEXEC)
    except FileNotFoundError:
        if rule.required:
            raise
        return None
