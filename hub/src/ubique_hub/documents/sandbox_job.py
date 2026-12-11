"""The job directory, and the worker's command line and environment.

Each job gets a fresh directory (0700) in the hub's temporary directory:

    ubique-job-XXXXXXXX/   the worker's working directory, HOME and the only place it may write
      request.json         converter name, params, input names (sandbox_protocol)
      in/<name>            the inputs
      tmp/                 TMPDIR
      cache/               XDG_CACHE_HOME (fontconfig, ...)

The hub always removes it afterwards, even when the worker left files it made unreadable.
"""

import logging
import os
import shutil
import stat
import sys
import tempfile
from collections.abc import Mapping

from ubique_hub.documents.sandbox_protocol import INPUT_DIR, REQUEST_FILE

log = logging.getLogger(__name__)

PREFIX = "ubique-job-"
SUBDIRS = (INPUT_DIR, "tmp", "cache")
WORKER_MODULE = "ubique_hub.documents.worker"


def make_dir() -> str:
    """A new, empty job directory, mode 0700."""
    return tempfile.mkdtemp(prefix=PREFIX)


def fill(job_dir: str, request: bytes, inputs: Mapping[str, bytes]) -> None:
    for sub in SUBDIRS:
        os.mkdir(os.path.join(job_dir, sub), 0o700)
    write(os.path.join(job_dir, REQUEST_FILE), request)
    for name, data in inputs.items():
        write(os.path.join(job_dir, INPUT_DIR, name), data)


def write(path: str, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    with open(fd, "wb") as f:
        f.write(data)


def remove(job_dir: str) -> None:
    """Delete the job directory and everything in it. Directories the worker made unreadable are opened
    up first; symlinks are removed, never followed, and nothing outside job_dir is touched."""
    open_up(job_dir)
    shutil.rmtree(job_dir, ignore_errors=True)
    if os.path.lexists(job_dir):
        log.warning("could not remove the document job directory %s", job_dir)


def open_up(root: str) -> None:
    """chmod 0700 root and every directory beneath it (not symlinks), top down, so rmtree can enter them."""
    chmod_dir(root)
    for directory, subdirs, _ in os.walk(root):
        for name in subdirs:
            chmod_dir(os.path.join(directory, name))


def chmod_dir(path: str) -> None:
    try:
        if stat.S_ISDIR(os.lstat(path).st_mode):
            os.chmod(path, 0o700)
    except OSError:
        pass


def environment(job_dir: str) -> dict[str, str]:
    """The worker's whole environment: nothing is inherited from the hub."""
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": job_dir,
        "TMPDIR": os.path.join(job_dir, "tmp"),
        "XDG_CACHE_HOME": os.path.join(job_dir, "cache"),
        "XDG_CONFIG_HOME": os.path.join(job_dir, "cache"),
        "XDG_DATA_HOME": os.path.join(job_dir, "cache"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "MALLOC_ARENA_MAX": "2",
    }


def command(job_dir: str, *, cpu_s: int, memory_bytes: int, file_bytes: int, open_files: int, fail_at: str = "") -> list[str]:
    """The worker's command line: this interpreter, isolated (-I: no PYTHON* variables, no user site, the
    working directory not on sys.path) and without writing bytecode (-B)."""
    argv = [sys.executable, "-I", "-B", "-m", WORKER_MODULE, "--job-dir", job_dir, "--parent", str(os.getpid())]
    argv += ["--cpu", str(cpu_s), "--memory", str(memory_bytes), "--file-size", str(file_bytes), "--open-files", str(open_files)]
    return argv + (["--fail-at", fail_at] if fail_at else [])
