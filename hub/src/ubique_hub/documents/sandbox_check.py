"""A quick check that the document sandbox works where it runs: `python -m ubique_hub.documents.sandbox_check`.

Run it as the hub's user under the hub's conditions after an install or upgrade (see the doc-sandbox
report for the systemd-run line). It runs a few jobs through run_job and prints one line per check;
the exit status is 0 only when every check passes. It reads no document and never opens a credential
itself: the probes run inside the sandbox, where every open must fail.

A denial passes only with the error the lockdown gives, for every target asked about: EPERM from seccomp
for a socket or a program, EACCES from Landlock for a path. So a missing lockdown cannot pass as
"connection refused" (nothing listening) or "no such file": only paths that exist are asked about, and
the hub's temporary directory, where the job directories are, always does.
"""

import asyncio
import os
import sys
import tempfile
import time
from collections.abc import Callable
from typing import Any

from ubique_hub.budget import Budget
from ubique_hub.documents.sandbox import run_job
from ubique_hub.documents.types import HubError

SECRET_PLACES = ("/run/credentials", "/etc/ubique-hub", "/var/lib/ubique-hub", "/var/lib/private/ubique-hub")
PROGRAMS = ("exec", "fork", "subprocess")
"""What selftest.run_programs tries."""

Check = tuple[str, str, dict[str, Any], Callable[[Any], bool]]


def secret_places(env: dict[str, str]) -> list[str]:
    """Where the hub keeps credentials and state, including systemd's directories for this process."""
    extra = [env[name] for name in ("CREDENTIALS_DIRECTORY", "STATE_DIRECTORY") if env.get(name)]
    return [*SECRET_PLACES, *extra]


def closed_places(env: dict[str, str]) -> list[str]:
    """The places the open check asks about: those of secret_places that exist (lexists only looks), and
    the hub's temporary directory."""
    return [p for p in secret_places(env) if os.path.lexists(p)] + [tempfile.gettempdir()]


def exactly(expected: Any) -> Callable[[Any], bool]:
    return lambda data: data == expected


def includes(expected: dict[str, Any]) -> Callable[[Any], bool]:
    """A dict result holding at least these keys with these values."""
    return lambda data: isinstance(data, dict) and all(k in data and data[k] == v for k, v in expected.items())


def checks(env: dict[str, str], hub_pid: int) -> list[Check]:
    places = closed_places(env)
    return [
        ("a job runs", "selftest.locked", {}, includes({"ppid": hub_pid, "root": "EACCES", "socket": "EPERM"})),
        ("no TCP, even to the hub's own port", "selftest.tcp_connect", {"host": "127.0.0.1", "port": 3490},
         exactly({"tcp": "EPERM"})),
        ("no programs or child processes", "selftest.run_programs", {}, exactly(dict.fromkeys(PROGRAMS, "EPERM"))),
        ("markdown imports and renders", "selftest.library_markdown", {"text": "# ok"},
         lambda data: "<h1>" in data["html"]),
        ("WeasyPrint renders a PDF", "selftest.library_pdf", {"html": "<p>ok</p>"}, lambda data: data["bytes"] > 0),
        ("credentials, state and other jobs cannot be opened", "selftest.open_paths", {"paths": places},
         exactly(dict.fromkeys(places, "EACCES"))),
    ]


async def run_check(converter: str, params: dict[str, Any], passes: Callable[[Any], bool]) -> tuple[bool, str]:
    budget = Budget(30.0, 100_000, time.monotonic, time.monotonic())
    try:
        result = await run_job(converter, {}, params, budget)
    except (HubError, ValueError) as e:
        return False, f"{type(e).__name__}: {e}"
    ok = passes(result.data)
    return ok, "" if ok else f"unexpected result {result.data!r:.200}"


async def check(env: dict[str, str]) -> list[tuple[str, bool, str]]:
    results = []
    for description, converter, params, passes in checks(env, os.getpid()):
        ok, detail = await run_check(converter, params, passes)
        results.append((description, ok, detail))
    return results


def main() -> int:
    results = asyncio.run(check(dict(os.environ)))
    for description, ok, detail in results:
        print(f"{'ok  ' if ok else 'FAIL'} {description}{': ' + detail if detail else ''}")
    return 0 if all(ok for _, ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
