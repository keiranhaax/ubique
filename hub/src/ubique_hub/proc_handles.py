"""The handle map: which device, and which agent boot, a process PID or a search sessionId belongs to.

Claude addresses a process session by its PID and a search by its sessionId, as in Desktop Commander.
The hub records each handle when start_process or start_search creates it, so that a later call without
deviceId goes to the device that owns the handle, and so that the agent's boot ID travels with every
session call (a restarted agent answers `agent_restarted` instead of touching a reused PID).

A process handle outlives its session. When the hub learns that a session is gone (the agent restarted,
or cleaned the session up), the handle is marked ended rather than deleted, and kept for ENDED_TTL_S:
every later call on that PID is then refused with the reason, kill_process never signals it, and the
handle still names its device. A new session with the same PID on the same device replaces it.

The map is a small SQLite file in the hub's state directory. The tools reach it through Handles, which
runs every operation on one worker thread that owns the connection: the event loop never waits on the
disk, and that thread is the file's only writer in the hub process. HandleStore itself is synchronous
and is used by one thread at a time.
"""

import asyncio
import os
import re
import shlex
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, TypeVar

from ubique_hub.redact import redact_text

FILE_NAME = "handles.sqlite3"

PROGRAM_PLACEHOLDER = "shell command"
"""The label stored when a command does not start with a plain executable name."""

_PROGRAM = re.compile(r"[A-Za-z0-9._+-]{1,32}")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

ENDED_TTL_S = 24 * 3600.0
"""How long a handle is kept after its session ended."""

HANDLE_TTL_S = 30 * 24 * 3600.0
"""Any handle older than this goes, ended or not (a session the hub never heard of again)."""

SEARCH_TTL_S = 2 * 3600.0
"""Search handles older than this are pruned: an agent search runs at most 10 minutes and its results
are kept 30 minutes after it ends."""

_SCHEMA = (
    # program holds only program_label(command), never the command line. ended: when the hub learned
    # the session was gone (NULL while it may be live). input_line: the output's line count when input
    # was sent and no output had followed yet (NULL otherwise).
    "CREATE TABLE IF NOT EXISTS process_handles (device_id TEXT NOT NULL, pid INTEGER NOT NULL, "
    "boot_id TEXT NOT NULL, program TEXT NOT NULL, created REAL NOT NULL, ended REAL, input_line INTEGER, "
    "PRIMARY KEY (device_id, pid))",
    "CREATE TABLE IF NOT EXISTS searches (session_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, "
    "boot_id TEXT NOT NULL, created REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS search_tallies (session_id TEXT PRIMARY KEY, context INTEGER NOT NULL, "
    "matches INTEGER)",
)


def command_words(command: str) -> list[str]:
    """The words of a command line as the shell splits them (quoted values stay whole), or split at
    whitespace when the quoting does not parse."""
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


def program_label(command: str) -> str:
    """The program a command line starts, by its base name, when that is a plain executable name
    (letters, digits and . _ + -, at most 32 characters); PROGRAM_PLACEHOLDER otherwise. Leading
    VAR=value assignments are skipped and the command is redacted first, so neither arguments, shell
    syntax nor a secret is kept."""
    for word in command_words(redact_text(command)):
        if not _ASSIGNMENT.match(word):
            name = os.path.basename(word)
            return name if _PROGRAM.fullmatch(name) else PROGRAM_PLACEHOLDER
    return PROGRAM_PLACEHOLDER


@dataclass(frozen=True)
class ProcessHandle:
    device_id: str
    pid: int
    boot_id: str
    program: str
    """The program label only (program_label); the command line is not kept."""
    ended: float | None = None
    """When the hub learned that the session is gone; None while it may be live."""
    input_line: int | None = None
    """The output's line count when input was last sent with no output after it yet."""


@dataclass(frozen=True)
class StoredTally:
    """What the hub knows about counting a search's matches: whether context lines were asked for
    (without them every result line is a match), and the final match count once the search is done."""

    context: bool
    matches: int | None


@dataclass(frozen=True)
class SearchHandle:
    device_id: str
    session_id: str
    boot_id: str


class HandleStore:
    """The handle map in one SQLite file, through one connection opened on first use. Use an instance
    from one thread only (Handles does this for the tools)."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self._clock = clock
        self._db: sqlite3.Connection | None = None

    @classmethod
    def in_dir(cls, state_dir: Path | str) -> "HandleStore":
        return cls(Path(state_dir) / FILE_NAME)

    def _connection(self) -> sqlite3.Connection:
        """The connection, opened with the tables in place on first use. The file is created 0600."""
        if self._db is None:
            os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
            db = sqlite3.connect(self.path, timeout=5)
            with db:
                for statement in _SCHEMA:
                    db.execute(statement)
            self._db = db
        return self._db

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._connection() as db:
            yield db

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None

    # --- processes ---------------------------------------------------------------------------------

    def add_process(self, device_id: str, pid: int, boot_id: str, command: str) -> None:
        """Record a new session under its program label. It replaces any handle with its PID on that
        device; the device's handles from other boots are marked ended (their sessions are gone)."""
        now = self._clock()
        with self._transaction() as db:
            db.execute(
                "DELETE FROM process_handles WHERE ended < ? OR created < ?", (now - ENDED_TTL_S, now - HANDLE_TTL_S)
            )
            db.execute(
                "UPDATE process_handles SET ended = ? WHERE device_id = ? AND boot_id != ? AND ended IS NULL",
                (now, device_id, boot_id),
            )
            db.execute(
                "INSERT OR REPLACE INTO process_handles VALUES (?, ?, ?, ?, ?, NULL, NULL)",
                (device_id, pid, boot_id, program_label(command), now),
            )

    def processes(self, pid: int) -> list[ProcessHandle]:
        """Every handle with this PID (one per device that has it), ended ones included."""
        return self._process_rows("pid = ?", (pid,))

    def device_processes(self, device_id: str) -> list[ProcessHandle]:
        return self._process_rows("device_id = ?", (device_id,))

    def mark_ended(self, device_id: str, pids: Iterable[int]) -> None:
        """Mark sessions as gone. A handle keeps the time it was first marked."""
        now = self._clock()
        with self._transaction() as db:
            db.executemany(
                "UPDATE process_handles SET ended = ? WHERE device_id = ? AND pid = ? AND ended IS NULL",
                [(now, device_id, pid) for pid in pids],
            )

    def set_input_line(self, device_id: str, pid: int, line: int | None) -> None:
        """Record the output's line count at an input no output has followed yet, or clear it."""
        with self._transaction() as db:
            db.execute(
                "UPDATE process_handles SET input_line = ? WHERE device_id = ? AND pid = ?", (line, device_id, pid)
            )

    def _process_rows(self, where: str, values: tuple) -> list[ProcessHandle]:
        query = (
            "SELECT device_id, pid, boot_id, program, ended, input_line FROM process_handles "
            f"WHERE {where} ORDER BY created, device_id"
        )
        with self._transaction() as db:
            return [ProcessHandle(*row) for row in db.execute(query, values)]

    # --- searches ----------------------------------------------------------------------------------

    def add_search(self, device_id: str, session_id: str, boot_id: str, context: bool = False) -> None:
        now = self._clock()
        with self._transaction() as db:
            db.execute("DELETE FROM searches WHERE created < ?", (now - SEARCH_TTL_S,))
            db.execute("DELETE FROM search_tallies WHERE session_id NOT IN (SELECT session_id FROM searches)")
            db.execute("INSERT OR REPLACE INTO searches VALUES (?, ?, ?, ?)", (session_id, device_id, boot_id, now))
            db.execute("INSERT OR REPLACE INTO search_tallies VALUES (?, ?, NULL)", (session_id, int(context)))

    def search_tally(self, session_id: str) -> StoredTally | None:
        with self._transaction() as db:
            row = db.execute(
                "SELECT context, matches FROM search_tallies WHERE session_id = ?", (session_id,)
            ).fetchone()
        return StoredTally(bool(row[0]), row[1]) if row else None

    def set_search_matches(self, session_id: str, matches: int) -> None:
        """Keep the final match count of a finished search, so it is counted only once."""
        with self._transaction() as db:
            db.execute("UPDATE search_tallies SET matches = ? WHERE session_id = ?", (matches, session_id))

    def search(self, session_id: str) -> SearchHandle | None:
        rows = self._search_rows("session_id = ?", (session_id,))
        return rows[0] if rows else None

    def device_searches(self, device_id: str) -> list[SearchHandle]:
        return self._search_rows("device_id = ?", (device_id,))

    def forget_search(self, session_id: str) -> None:
        with self._transaction() as db:
            db.execute("DELETE FROM searches WHERE session_id = ?", (session_id,))
            db.execute("DELETE FROM search_tallies WHERE session_id = ?", (session_id,))

    def _search_rows(self, where: str, values: tuple) -> list[SearchHandle]:
        query = f"SELECT device_id, session_id, boot_id FROM searches WHERE {where} ORDER BY created"
        with self._transaction() as db:
            return [SearchHandle(*row) for row in db.execute(query, values)]


# --- the tools' view: every operation on the worker thread ---------------------------------------

_WORKER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ubique-handles")
_STORES: dict[Path, HandleStore] = {}
T = TypeVar("T")


class Handles:
    """The handle map as the tools use it. Each operation runs HandleStore on the single worker
    thread, so the event loop never blocks on SQLite and one thread writes the file. One HandleStore
    (one connection) serves each state directory."""

    def __init__(self, store: HandleStore) -> None:
        self.store = store

    @classmethod
    def for_state_dir(cls, state_dir: Path | str) -> "Handles":
        path = Path(state_dir).resolve() / FILE_NAME
        return cls(_STORES.setdefault(path, HandleStore(path)))

    async def _run(self, method: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        return await asyncio.get_running_loop().run_in_executor(_WORKER, partial(method, *args, **kwargs))

    async def add_process(self, device_id: str, pid: int, boot_id: str, command: str) -> None:
        await self._run(self.store.add_process, device_id, pid, boot_id, command)

    async def processes(self, pid: int) -> list[ProcessHandle]:
        return await self._run(self.store.processes, pid)

    async def device_processes(self, device_id: str) -> list[ProcessHandle]:
        return await self._run(self.store.device_processes, device_id)

    async def mark_ended(self, device_id: str, pids: Iterable[int]) -> None:
        await self._run(self.store.mark_ended, device_id, list(pids))

    async def set_input_line(self, device_id: str, pid: int, line: int | None) -> None:
        await self._run(self.store.set_input_line, device_id, pid, line)

    async def add_search(self, device_id: str, session_id: str, boot_id: str, context: bool = False) -> None:
        await self._run(self.store.add_search, device_id, session_id, boot_id, context=context)

    async def search_tally(self, session_id: str) -> StoredTally | None:
        return await self._run(self.store.search_tally, session_id)

    async def set_search_matches(self, session_id: str, matches: int) -> None:
        await self._run(self.store.set_search_matches, session_id, matches)

    async def search(self, session_id: str) -> SearchHandle | None:
        return await self._run(self.store.search, session_id)

    async def device_searches(self, device_id: str) -> list[SearchHandle]:
        return await self._run(self.store.device_searches, device_id)

    async def forget_search(self, session_id: str) -> None:
        await self._run(self.store.forget_search, session_id)
