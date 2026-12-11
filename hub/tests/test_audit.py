"""The SQLite audit log behind the pipeline's AuditSink: what it stores, how it reads back, retention.

These call the sink directly, the way the pipeline (record) and the admin tools (recent, usage) do.
The MCP-level checks (get_recent_tool_calls, get_usage_stats) are in test_admin.py.
"""

import asyncio
import logging
import re
import sqlite3
import stat
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ubique_hub.audit import (
    ARGUMENT_TEXT_LIMIT,
    ARGUMENTS_LIMIT,
    FILE_NAME,
    OUTPUT_LIMIT,
    CallQuery,
    CallRecord,
    SqliteAuditLog,
    clip,
    create_sink,
)
from ubique_hub.config import ConfigError, load_settings
from ubique_hub.redact import MARKER

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 12, 2, 12, 0, 0, 123456, tzinfo=UTC)
FAKE_TOKEN = "ghp_" + "Zz9Yy8Xx7Ww6Vv5Uu4Tt3Ss2Rr1Qq0Pp9Oo8"
CUT = re.compile(r"… \[([\d,]+) more characters not stored\]$")
TICK = timedelta(milliseconds=20)


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now
        self.error: Exception | None = None
        """Raised once, by the next call, when set."""

    def __call__(self) -> datetime:
        error, self.error = self.error, None
        if error is not None:
            raise error
        return self.now


def call(
    tool: str = "read_file",
    *,
    at: datetime = NOW,
    device: str | None = "vps",
    ok: bool = True,
    ms: int = 5,
    arguments: dict | None = None,
    result: str = "ok",
) -> CallRecord:
    arguments = arguments if arguments is not None else {"path": "/tmp/a"}
    return CallRecord(at, tool, device, arguments, result, ms, ok)


@pytest.fixture
def clock() -> Clock:
    return Clock(NOW)


@pytest.fixture
async def log(tmp_path: Path, clock: Clock):
    sink = SqliteAuditLog(tmp_path / FILE_NAME, clock=clock)
    yield sink
    await sink.close()


async def test_a_call_is_stored_and_read_back(log):
    await log.record(call("write_file", arguments={"path": "/tmp/x", "content": "hi", "deviceId": "vps"}, ms=42))
    page = await log.recent(CallQuery())
    [stored] = page.calls
    assert page.matched == 1
    assert stored.timestamp == NOW
    assert (stored.tool, stored.device_id, stored.duration_ms, stored.ok) == ("write_file", "vps", 42, True)
    assert stored.arguments == {"path": "/tmp/x", "content": "hi", "deviceId": "vps"}
    assert stored.result == "ok"


async def test_arguments_and_outputs_are_redacted_before_they_are_stored(log, tmp_path):
    arguments = {"command": f"echo GITHUB_TOKEN={FAKE_TOKEN}", "timeout_ms": 3000}
    await log.record(call("start_process", arguments=arguments, result=f"GITHUB_TOKEN={FAKE_TOKEN}\ndone", ok=False))
    [stored] = (await log.recent(CallQuery())).calls
    assert stored.arguments == {"command": f"echo GITHUB_TOKEN={MARKER}", "timeout_ms": 3000}
    assert stored.result == f"GITHUB_TOKEN={MARKER}\ndone"
    assert stored.ok is False
    await log.close()
    stored_bytes = b"".join(p.read_bytes() for p in tmp_path.iterdir())
    assert FAKE_TOKEN.encode() not in stored_bytes


def assert_cut(stored: str, original: str, limit: int) -> None:
    """stored is the start of original plus a marker that counts the rest, all within limit characters."""
    marker = CUT.search(stored)
    assert marker is not None, stored[-80:]
    kept = stored[: marker.start()]
    assert original.startswith(kept)
    assert len(kept) + int(marker.group(1).replace(",", "")) == len(original)
    assert len(stored) <= limit


async def test_long_outputs_and_argument_strings_are_cut_to_their_limits_marker_included(log):
    content = "x" * (ARGUMENT_TEXT_LIMIT + 500)
    output = "y" * (OUTPUT_LIMIT + 1234)
    await log.record(call("write_file", arguments={"path": "/tmp/big", "content": content}, result=output))
    [stored] = (await log.recent(CallQuery())).calls
    assert stored.arguments["path"] == "/tmp/big"
    assert_cut(stored.arguments["content"], content, ARGUMENT_TEXT_LIMIT)
    assert_cut(stored.result, output, OUTPUT_LIMIT)


async def test_a_secret_cut_in_half_by_the_limit_is_still_redacted(log):
    output = "z" * (OUTPUT_LIMIT - 10) + f" {FAKE_TOKEN} tail"
    await log.record(call(result=output))
    [stored] = (await log.recent(CallQuery())).calls
    assert FAKE_TOKEN[:9] not in stored.result


async def test_arguments_too_large_even_after_cutting_strings_are_kept_as_cut_text(log):
    paths = [f"/srv/data/file-{i:05}.txt" for i in range(2000)]
    await log.record(call("read_multiple_files", arguments={"paths": paths}))
    [stored] = (await log.recent(CallQuery())).calls
    assert isinstance(stored.arguments, str)
    assert stored.arguments.startswith('{"paths": ["/srv/data/file-00000.txt"')
    assert CUT.search(stored.arguments)
    assert len(stored.arguments) <= ARGUMENTS_LIMIT


async def test_recent_calls_are_newest_first_and_filtered(log):
    calls = [
        (1, "read_file", "vps"),
        (2, "list_devices", None),
        (3, "read_file", "mac1"),
        (4, "start_process", "vps"),
        (5, "read_file", "vps"),
    ]
    for minutes, tool, device in calls:
        await log.record(call(tool, at=NOW + timedelta(minutes=minutes), device=device))
    newest = await log.recent(CallQuery(limit=2))
    assert [(c.tool, c.timestamp.minute) for c in newest.calls] == [("read_file", 5), ("start_process", 4)]
    assert newest.matched == 5
    reads = await log.recent(CallQuery(tool="read_file"))
    assert [c.timestamp.minute for c in reads.calls] == [5, 3, 1]
    on_vps = await log.recent(CallQuery(device_id="vps"))
    assert [c.timestamp.minute for c in on_vps.calls] == [5, 4, 1]
    since = await log.recent(CallQuery(since=NOW + timedelta(minutes=3)))
    assert [c.timestamp.minute for c in since.calls] == [5, 4, 3]
    combined = await log.recent(CallQuery(limit=1, tool="read_file", device_id="vps", since=NOW))
    assert [c.timestamp.minute for c in combined.calls] == [5]
    assert combined.matched == 2


async def test_calls_in_the_same_microsecond_keep_their_order(log):
    for tool in ("read_file", "write_file", "get_file_info"):
        await log.record(call(tool))
    assert [c.tool for c in (await log.recent(CallQuery())).calls] == ["get_file_info", "write_file", "read_file"]


async def test_usage_rows_group_calls_by_tool_and_device(log):
    await log.record(call("read_file", device="vps", ms=10, at=NOW))
    await log.record(call("read_file", device="vps", ms=30, ok=False, at=NOW + timedelta(seconds=1)))
    await log.record(call("read_file", device="mac1", ms=7))
    await log.record(call("list_devices", device=None, ms=3))
    rows = {(r.tool, r.device_id): r for r in await log.usage()}
    assert set(rows) == {("read_file", "vps"), ("read_file", "mac1"), ("list_devices", None)}
    vps = rows["read_file", "vps"]
    assert (vps.calls, vps.failed, vps.total_ms, vps.max_ms) == (2, 1, 40, 30)
    assert (vps.first, vps.last) == (NOW, NOW + timedelta(seconds=1))


async def test_calls_older_than_30_days_are_purged_when_the_log_opens(tmp_path, clock):
    path = tmp_path / FILE_NAME
    first = SqliteAuditLog(path, clock=clock)
    await first.record(call("read_file", at=NOW - timedelta(days=31)))
    await first.record(call("write_file", at=NOW - timedelta(days=29)))
    assert (await first.recent(CallQuery())).matched == 2  # not purged until the log opens again or a day passes
    await first.close()
    reopened = SqliteAuditLog(path, clock=clock)
    try:
        assert [c.tool for c in (await reopened.recent(CallQuery())).calls] == ["write_file"]
    finally:
        await reopened.close()


async def page_once(log: SqliteAuditLog, matched: int, timeout_s: float = 5.0):
    """The log's calls once `matched` remain (or after timeout_s, whatever is there then)."""
    deadline = time.monotonic() + timeout_s
    while (page := await log.recent(CallQuery())).matched != matched and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    return page


async def test_old_calls_are_purged_on_a_timer_without_waiting_for_another_call(tmp_path, clock):
    log = SqliteAuditLog(tmp_path / FILE_NAME, clock=clock, purge_every=TICK)
    try:
        await log.record(call("read_file", at=NOW - timedelta(days=30, minutes=1)))
        await log.record(call("write_file", at=NOW - timedelta(days=29)))
        page = await page_once(log, 1)  # nothing is recorded from here on
        assert [c.tool for c in page.calls] == ["write_file"]
    finally:
        await log.close()


async def test_a_failed_purge_is_logged_and_the_timer_keeps_going(tmp_path, clock, caplog):
    caplog.set_level(logging.ERROR, logger="ubique_hub.audit")
    log = SqliteAuditLog(tmp_path / FILE_NAME, clock=clock, purge_every=TICK)
    clock.error = sqlite3.OperationalError("database is locked")  # only the timer reads the clock from here on
    try:
        await log.record(call("read_file", at=NOW - timedelta(days=31)))
        assert (await page_once(log, 0)).matched == 0
        assert "audit log purge failed" in caplog.text
    finally:
        await log.close()


async def test_the_purge_timer_stops_when_the_log_closes(tmp_path):
    path = tmp_path / FILE_NAME
    log = SqliteAuditLog(path)

    def timers() -> list[threading.Thread]:
        return [thread for thread in threading.enumerate() if thread.name == f"ubique-audit-purge {path}"]

    assert [thread.is_alive() for thread in timers()] == [True]
    await log.close()
    assert timers() == []


async def test_the_log_file_is_private_and_uses_wal(log, tmp_path):
    await log.record(call())
    path = tmp_path / FILE_NAME
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with sqlite3.connect(path) as other:
        assert other.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_a_damaged_log_stops_startup_with_a_message_naming_the_file(tmp_path):
    path = tmp_path / FILE_NAME
    path.write_bytes(b"this is not a database" * 100)
    with pytest.raises(ConfigError) as caught:
        SqliteAuditLog(path)
    assert str(path) in str(caught.value)
    assert "move it aside" in str(caught.value)


async def test_create_sink_keeps_the_log_in_the_state_directory(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    overrides = {"devices_file": str(tmp_path / "d.yaml"), "credentials_dir": str(tmp_path), "state_dir": str(state)}
    sink = create_sink(load_settings(None, env={}, overrides=overrides))
    try:
        await sink.record(call())
        assert (await sink.recent(CallQuery())).matched == 1
        assert (state / FILE_NAME).exists()
    finally:
        await sink.close()


def test_clip_leaves_short_text_alone_and_fits_its_marker_inside_the_limit():
    assert clip("abc", 3) == "abc"
    assert clip("a" * 100, 50) == "a" * 16 + "… [84 more characters not stored]"
