"""The ubique-hub command.

    ubique-hub [--config hub.toml] [--host H] [--port P] [--devices FILE] [--credentials-dir DIR]
               [--state-dir DIR] [--log-level LEVEL] [--check]

Flags override the config file. --check loads and validates the config, devices file, device tokens
and hub secret, runs the document sandbox's own check (documents.sandbox_check: six short jobs, about
1.5 s), then exits without serving. Exit status 2 means the hub cannot start; 1 means it could start but
the document sandbox failed its check, so every document conversion would fail. The message on stderr
says why.

A normal start does not wait for the sandbox: once the hub serves, the same check runs as a background
task in the hub's event loop (its jobs are subprocesses, one at a time, so it never blocks the loop) and
logs one line: the sandbox is available, or a warning naming the failed check and its step. A hub
without a working sandbox still serves files, search and processes; each document job fails closed.
"""

import argparse
import asyncio
import contextlib
import logging
import os
import sys
import time
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette

from ubique_hub.config import ConfigError, Settings, load_settings
from ubique_hub.credentials import CredentialError
from ubique_hub.devices import DeviceFileError
from ubique_hub.documents import sandbox_check
from ubique_hub.server import create_app

OVERRIDES = ("host", "port", "devices_file", "credentials_dir", "state_dir")

log = logging.getLogger(__name__)

CheckResult = tuple[str, bool, str]
"""One sandbox check: its description, whether it passed, and what went wrong."""

DOCUMENTS_WOULD_FAIL = (
    "ubique-hub: the hub would start, but every document conversion would fail (files, search and processes "
    "would work)."
)
DETAIL_CHARS = 600
"""Most characters of a failed check's detail in the startup warning."""


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="ubique-hub", description="Ubique MCP hub")
    parser.add_argument("--config", type=Path, help="hub config file (TOML)")
    parser.add_argument("--host", help="listen address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, help="listen port (default 3490)")
    parser.add_argument("--devices", dest="devices_file", help="devices.yaml")
    parser.add_argument("--credentials-dir", help="directory with the hub secret and device tokens")
    parser.add_argument("--state-dir", help="directory for the hub's own state")
    parser.add_argument("--log-level", default="info", choices=["debug", "info", "warning", "error"])
    parser.add_argument("--check", action="store_true", help="validate everything and check the sandbox, then exit")
    return parser.parse_args(argv)


def overrides(args: argparse.Namespace) -> dict[str, Any]:
    return {key: getattr(args, key) for key in OVERRIDES if getattr(args, key) is not None}


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=args.log_level.upper(), format="%(levelname)s %(name)s: %(message)s")
    if args.log_level != "debug":
        logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per health poll otherwise
    try:
        settings = load_settings(args.config, overrides=overrides(args))
        app = create_app(settings)
    except (ConfigError, DeviceFileError, CredentialError) as e:
        print(f"ubique-hub: {e}", file=sys.stderr)
        return 2
    if args.check:
        return check(app)
    serve(app, settings, args.log_level)
    return 0


# --- the document sandbox ---------------------------------------------------------------------------


async def sandbox_results() -> list[CheckResult]:
    """sandbox_check's results; a check that could not run at all is one failed result."""
    try:
        return await sandbox_check.check(dict(os.environ))
    except Exception as e:  # the report must say something, whatever went wrong
        return [("the sandbox check runs", False, f"{type(e).__name__}: {e}")]


def failures(results: Sequence[CheckResult]) -> list[CheckResult]:
    return [result for result in results if not result[1]]


def sandbox_line(results: Sequence[CheckResult], seconds: float) -> tuple[int, str]:
    """The startup log line about the sandbox, with its level."""
    failed = failures(results)
    if not failed:
        return logging.INFO, f"document sandbox available: {len(results)} of {len(results)} checks passed in {seconds:.1f} s"
    description, _, detail = failed[0]
    return logging.WARNING, (
        f'document sandbox not available: {len(failed)} of {len(results)} checks failed, first "{description}": '
        f"{detail[:DETAIL_CHARS]}. Document conversions will fail; files, search and processes work."
    )


async def report_sandbox(clock: Callable[[], float] = time.monotonic) -> None:
    """Run the sandbox check and log one line about it."""
    started = clock()
    results = await sandbox_results()
    level, line = sandbox_line(results, clock() - started)
    log.log(level, "%s", line)


def with_sandbox_report(lifespan: Callable[[Any], Any]) -> Callable[[Any], Any]:
    """lifespan, plus report_sandbox as a background task from the moment the hub serves until it stops
    (cancelled at shutdown if still running; the sandbox then kills its worker and removes the job)."""

    @contextlib.asynccontextmanager
    async def wrapped(app: Any) -> AsyncIterator[Any]:
        async with lifespan(app) as state:
            task = asyncio.create_task(report_sandbox())
            try:
                yield state
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    return wrapped


# --- --check and serving -----------------------------------------------------------------------------


def check(app: Starlette) -> int:
    hub = app.state.hub
    ids = ", ".join(d.id for d in hub.registry.devices)
    count = len(hub.registry.devices)
    asyncio.run(hub.aclose())
    line = f"ubique-hub: configuration OK: {count} device{'s' if count != 1 else ''} ({ids})"
    results = asyncio.run(sandbox_results())
    failed = failures(results)
    if not failed:
        print(f"{line}; document sandbox OK ({len(results)} checks passed)")
        return 0
    print(line)
    for description, _, detail in failed:
        print(f'ubique-hub: the document sandbox failed its check "{description}": {detail}', file=sys.stderr)
    print(DOCUMENTS_WOULD_FAIL, file=sys.stderr)
    return 1


def serve(app: Starlette, settings: Settings, log_level: str) -> None:
    app.router.lifespan_context = with_sandbox_report(app.router.lifespan_context)
    uvicorn.run(app, host=settings.host, port=settings.port, log_level=log_level, access_log=False)
