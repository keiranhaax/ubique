"""The audit log: one SQLite row per tool call, sent by the call pipeline.

The pipeline is the only caller of `record`; tools never record anything themselves. The admin tools
query the same sink: `recent` backs get_recent_tool_calls and `usage` backs get_usage_stats. server.py
only calls `create_sink(settings)`.

SQLite file `audit.sqlite3` in the hub's state directory (mode 0600, WAL). The hub process is its only
writer: every database operation runs on one worker thread that owns the connection, so the event loop
never waits on the disk. Before a row is written, arguments and output are redacted (ubique_hub.redact)
and cut to size, a marker saying how much was dropped included in the size. Rows older than 30 days are
deleted when the log opens and then once a day by a timer thread the log owns; close() stops it.
"""

import asyncio
import json
import logging
import os
import sqlite3
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, TypeVar

from ubique_hub.config import ConfigError, Settings
from ubique_hub.redact import redact_arguments, redact_text

FILE_NAME = "audit.sqlite3"
RETENTION = timedelta(days=30)
PURGE_INTERVAL = timedelta(days=1)
OUTPUT_LIMIT = 4000
"""Most characters of a call's output kept in the log, cut marker included (Desktop Commander keeps 4 KiB)."""
ARGUMENT_TEXT_LIMIT = 1000
"""Most characters kept of each string inside the arguments (file content, long commands), marker included."""
ARGUMENTS_LIMIT = 8000
"""Most characters kept of the arguments' JSON; past this they are stored as cut text instead of an object."""

_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    tool TEXT NOT NULL,
    device_id TEXT,
    arguments TEXT NOT NULL,
    result TEXT NOT NULL,
    duration_ms INTEGER NOT NULL,
    ok INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS calls_by_time ON calls (ts);
"""

T = TypeVar("T")

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CallRecord:
    timestamp: datetime
    """When the call started, timezone-aware UTC."""
    tool: str
    device_id: str | None
    """The enrolled device the call ran on (or that the deviceId sent names), pipeline.UNKNOWN_DEVICE when
    the deviceId sent names no enrolled device, or None when there was none. Never other caller text."""
    arguments: Mapping[str, Any]
    """The arguments exactly as Claude sent them, deviceId included. Not redacted: the sink redacts."""
    result: str
    """The response text (images summarised), or the error message when ok is False."""
    duration_ms: int
    ok: bool


@dataclass(frozen=True)
class StoredCall:
    """A call as the log keeps it: redacted and cut to size."""

    timestamp: datetime
    tool: str
    device_id: str | None
    arguments: Any
    """The arguments object, or its cut JSON text when it was too large to keep whole."""
    result: str
    duration_ms: int
    ok: bool


@dataclass(frozen=True)
class CallQuery:
    limit: int = 50
    tool: str | None = None
    device_id: str | None = None
    since: datetime | None = None
    """Only calls that started at or after this moment."""


@dataclass(frozen=True)
class CallPage:
    calls: list[StoredCall]
    """Newest first, at most query.limit."""
    matched: int
    """How many calls match the query in all."""


@dataclass(frozen=True)
class UsageRow:
    """Totals for one (tool, device) pair over everything the log keeps."""

    tool: str
    device_id: str | None
    calls: int
    failed: int
    total_ms: int
    max_ms: int
    first: datetime
    last: datetime


class AuditSink(Protocol):
    async def record(self, record: CallRecord) -> None:
        """Store one call. The pipeline logs and ignores any exception."""
        ...

    async def recent(self, query: CallQuery) -> CallPage:
        """Stored calls matching the query, newest first."""
        ...

    async def usage(self) -> list[UsageRow]:
        """Call counts, failures and durations per tool and device."""
        ...

    async def close(self) -> None:
        """Flush and release resources at hub shutdown."""
        ...


def format_time(moment: datetime) -> str:
    """Fixed-width UTC text, so stored times sort and compare as strings."""
    aware = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
    return aware.strftime(_TIME_FORMAT)


def parse_time(text: str) -> datetime:
    return datetime.strptime(text, _TIME_FORMAT).replace(tzinfo=UTC)


def clip(text: str, limit: int) -> str:
    """text unchanged if it fits in limit characters; else its start and a marker saying how many characters
    were dropped, together at most limit characters (limit must leave room for the marker)."""
    if len(text) <= limit:
        return text
    kept = max(0, limit - len(_cut_marker(len(text))))
    return text[:kept] + _cut_marker(len(text) - kept)


def _cut_marker(dropped: int) -> str:
    return f"… [{dropped:,} more characters not stored]"


def _clip_strings(value: Any) -> Any:
    if isinstance(value, str):
        return clip(value, ARGUMENT_TEXT_LIMIT)
    if isinstance(value, dict):
        return {key: _clip_strings(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_clip_strings(item) for item in value]
    return value


def stored_arguments(arguments: Mapping[str, Any]) -> str:
    """The arguments as stored: redacted, long strings cut, as JSON (cut text if still too long)."""
    text = json.dumps(_clip_strings(redact_arguments(arguments)), ensure_ascii=False, default=str)
    return clip(text, ARGUMENTS_LIMIT)


def stored_output(result: str) -> str:
    """The output as stored: redacted first (so a cut cannot split a secret past the redactor), then cut."""
    return clip(redact_text(result), OUTPUT_LIMIT)


def parse_arguments(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return text


def _row(record: CallRecord) -> tuple[Any, ...]:
    return (
        format_time(record.timestamp),
        record.tool,
        record.device_id,
        stored_arguments(record.arguments),
        stored_output(record.result),
        record.duration_ms,
        int(record.ok),
    )


def _stored(row: tuple[Any, ...]) -> StoredCall:
    ts, tool, device_id, arguments, result, duration_ms, ok = row
    return StoredCall(parse_time(ts), tool, device_id, parse_arguments(arguments), result, duration_ms, bool(ok))


def _usage(row: tuple[Any, ...]) -> UsageRow:
    tool, device_id, calls, failed, total_ms, max_ms, first, last = row
    return UsageRow(tool, device_id, calls, failed, total_ms, max_ms, parse_time(first), parse_time(last))


def filters(query: CallQuery) -> tuple[str, list[Any]]:
    """The WHERE clause (empty when nothing is filtered) and its parameters."""
    since = format_time(query.since) if query.since is not None else None
    terms = [("tool = ?", query.tool), ("device_id = ?", query.device_id), ("ts >= ?", since)]
    used = [(sql, value) for sql, value in terms if value is not None]
    where = " WHERE " + " AND ".join(sql for sql, _ in used) if used else ""
    return where, [value for _, value in used]


def _utcnow() -> datetime:
    return datetime.now(UTC)


class SqliteAuditLog:
    def __init__(
        self, path: Path, *, clock: Callable[[], datetime] = _utcnow, purge_every: timedelta = PURGE_INTERVAL
    ) -> None:
        """Open (or create) the log at path, purge old rows and start the purge timer (every purge_every).
        Raises ConfigError if it cannot open the log."""
        self.path = path
        self._clock = clock
        self._db: sqlite3.Connection | None = None
        self._closed = False
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ubique-audit")
        try:
            self._executor.submit(self._open).result()
        except (sqlite3.Error, OSError) as e:
            self._executor.shutdown()
            raise ConfigError(f"{path}: cannot use the audit log ({e}); move it aside to start a new one") from None
        self._stopping = threading.Event()
        every_s = purge_every.total_seconds()
        name = f"ubique-audit-purge {path}"
        self._timer = threading.Thread(target=self._purge_on_timer, args=(every_s,), name=name, daemon=True)
        self._timer.start()

    async def record(self, record: CallRecord) -> None:
        await self._run(self._insert, record)

    async def recent(self, query: CallQuery) -> CallPage:
        return await self._run(self._recent, query)

    async def usage(self) -> list[UsageRow]:
        return await self._run(self._usage_rows)

    async def close(self) -> None:
        """Stop the purge timer, close the database and stop the worker thread. Closing twice is harmless."""
        if self._closed:
            return
        self._closed = True
        self._stopping.set()
        self._timer.join()
        await self._run(self._connection().close)
        self._executor.shutdown()

    async def _run(self, function: Callable[..., T], *args: Any) -> T:
        return await asyncio.get_running_loop().run_in_executor(self._executor, function, *args)

    def _purge_on_timer(self, every_s: float) -> None:
        """The timer thread: hand a purge to the worker every every_s seconds until close()."""
        while not self._stopping.wait(every_s):
            self._executor.submit(self._purge_logged)

    # --- on the worker thread ------------------------------------------------------------------

    def _connection(self) -> sqlite3.Connection:
        assert self._db is not None
        return self._db

    def _open(self) -> None:
        os.close(os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600))
        db = sqlite3.connect(self.path, isolation_level=None)
        try:
            db.execute("PRAGMA busy_timeout = 5000")
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA synchronous = NORMAL")
            db.executescript(_SCHEMA)
        except sqlite3.Error:
            db.close()
            raise
        self._db = db
        self._purge()

    def _purge(self) -> None:
        cutoff = format_time(self._clock() - RETENTION)
        self._connection().execute("DELETE FROM calls WHERE ts < ?", (cutoff,))

    def _purge_logged(self) -> None:
        """A timer purge: a failure is logged and the next one tries again."""
        try:
            self._purge()
        except Exception:
            log.exception("audit log purge failed; the timer will try again")

    def _insert(self, record: CallRecord) -> None:
        self._connection().execute(
            "INSERT INTO calls (ts, tool, device_id, arguments, result, duration_ms, ok) VALUES (?, ?, ?, ?, ?, ?, ?)",
            _row(record),
        )

    def _recent(self, query: CallQuery) -> CallPage:
        where, params = filters(query)
        db = self._connection()
        rows = db.execute(
            "SELECT ts, tool, device_id, arguments, result, duration_ms, ok FROM calls"
            f"{where} ORDER BY ts DESC, id DESC LIMIT ?",
            [*params, query.limit],
        ).fetchall()
        [(matched,)] = db.execute(f"SELECT COUNT(*) FROM calls{where}", params).fetchall()
        return CallPage([_stored(row) for row in rows], matched)

    def _usage_rows(self) -> list[UsageRow]:
        rows = self._connection().execute(
            "SELECT tool, device_id, COUNT(*), SUM(ok = 0), SUM(duration_ms), MAX(duration_ms), MIN(ts), MAX(ts)"
            " FROM calls GROUP BY tool, device_id ORDER BY tool, device_id"
        ).fetchall()
        return [_usage(row) for row in rows]


def create_sink(settings: Settings) -> AuditSink:
    """The hub's audit log, in settings.state_dir (which exists when this runs)."""
    return SqliteAuditLog(settings.state_dir / FILE_NAME)
