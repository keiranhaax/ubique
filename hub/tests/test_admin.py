"""The admin tools through MCP, the way Claude calls them: get_config, set_config_value,
get_recent_tool_calls, get_usage_stats and shutdown.

History and stats tests use their own hub (make_hub) so the calls they count are theirs alone. shutdown
runs against its own temporary agent: it disables the agent it reaches.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from conftest import EXAMPLE_POLICY

from ubique_hub import __version__
from ubique_hub.audit import FILE_NAME, OUTPUT_LIMIT, CallRecord, SqliteAuditLog
from ubique_hub.pipeline import UNKNOWN_DEVICE
from ubique_hub.redact import MARKER
from ubique_hub.runtime_config import DEFAULTS
from ubique_hub.runtime_config import FILE_NAME as RUNTIME_FILE

FAKE_GITHUB = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
FAKE_ANTHROPIC = "sk-ant-api03-" + "Zx9Yw8Vu7Ts6Rq5Po4Nm3Lk2Ji1Hg0Fe-dcbaZYXW"


def seed_log(state_dir: Path, *records: CallRecord) -> None:
    """Write records into the audit log a hub will open from state_dir."""
    state_dir.mkdir(mode=0o700, exist_ok=True)

    async def write() -> None:
        log = SqliteAuditLog(state_dir / FILE_NAME)
        for record in records:
            await log.record(record)
        await log.close()

    asyncio.run(write())


def old_call(tool: str, *, days: float, result: str = "ok") -> CallRecord:
    return CallRecord(datetime.now(UTC) - timedelta(days=days), tool, "test", {"path": "/tmp/x"}, result, 3, True)


# --- get_recent_tool_calls -------------------------------------------------------------------------


def test_calls_appear_in_history_with_secrets_redacted(make_hub, real_agent, workspace):
    hub = make_hub(real_agent)
    started = hub.call("start_process", command=f"echo GITHUB_TOKEN={FAKE_GITHUB}", timeout_ms=3000)
    assert FAKE_GITHUB in started.text  # the real reply is not redacted; only the log is
    env_file = workspace / ".env"
    hub.call("write_file", path=str(env_file), content=f"API_KEY={FAKE_ANTHROPIC}\nNAME=ubique\n")

    reply = hub.call("get_recent_tool_calls")
    assert not reply.is_error, reply.text
    assert FAKE_GITHUB not in reply.text and FAKE_ANTHROPIC not in reply.text
    data = reply.json()
    write, start = data["calls"]
    assert (data["returned"], data["matched"]) == (2, 2)
    assert (write["toolName"], write["deviceId"], write["ok"]) == ("write_file", "test", True)
    assert write["arguments"] == {"path": str(env_file), "content": f"API_KEY={MARKER}\nNAME=ubique\n"}
    assert (start["toolName"], start["deviceId"]) == ("start_process", "test")
    assert start["arguments"] == {"command": f"echo GITHUB_TOKEN={MARKER}", "timeout_ms": 3000}
    assert f"GITHUB_TOKEN={MARKER}" in start["output"]
    assert isinstance(start["durationMs"], int)
    assert datetime.fromisoformat(write["timestamp"]) >= datetime.fromisoformat(start["timestamp"])

    audit_files = [p for p in Path(hub.settings.state_dir).iterdir() if p.name.startswith(FILE_NAME)]
    stored = b"".join(p.read_bytes() for p in audit_files)
    assert FAKE_GITHUB.encode() not in stored and FAKE_ANTHROPIC.encode() not in stored


def test_history_filters_by_tool_device_time_and_count(make_hub, real_agent, offline_device):
    hub = make_hub(real_agent, offline_device("mac1"))
    hub.call("list_devices")
    hub.call("get_config", deviceId="test")
    hub.call("list_devices")
    hub.call("get_config", deviceId="mac1")  # fails: offline, but still recorded

    devices = hub.call("get_recent_tool_calls", toolName="list_devices").json()
    assert [c["toolName"] for c in devices["calls"]] == ["list_devices", "list_devices"]
    newest = hub.call("get_recent_tool_calls", maxResults=1).json()
    assert [c["toolName"] for c in newest["calls"]] == ["get_recent_tool_calls"]
    assert (newest["returned"], newest["matched"]) == (1, 5)

    on_mini = hub.call("get_recent_tool_calls", deviceId="mac1").json()["calls"]
    assert [(c["toolName"], c["ok"]) for c in on_mini] == [("get_config", False)]
    assert "offline" in on_mini[0]["output"]
    on_test = hub.call("get_recent_tool_calls", deviceId="test").json()["calls"]
    assert [c["toolName"] for c in on_test] == ["get_config"]

    second = hub.call("get_recent_tool_calls", toolName="get_config").json()["calls"][-1]["timestamp"]
    since = hub.call("get_recent_tool_calls", since=second, maxResults=1000).json()["calls"]
    assert [c["toolName"] for c in since][-3:] == ["get_config", "list_devices", "get_config"]
    assert all(c["timestamp"] >= second for c in since)


def test_history_accepts_a_naive_since_as_utc(make_hub, real_agent):
    hub = make_hub(real_agent)
    hub.call("list_devices")
    later = (datetime.now(UTC) + timedelta(minutes=5)).replace(tzinfo=None).isoformat()
    assert hub.call("get_recent_tool_calls", since=later).json()["calls"] == []


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"since": "yesterday"}, "since must be an ISO 8601 date-time"),
        ({"deviceId": "nope"}, 'Unknown deviceId "nope". Enrolled devices: test'),
        ({"maxResults": 0}, "Invalid arguments for get_recent_tool_calls"),
        ({"maxResults": 1.5}, "maxResults must be a whole number, not 1.5"),
    ],
)
def test_history_refuses_bad_filters(hub, arguments, message):
    reply = hub.call("get_recent_tool_calls", **arguments)
    assert reply.is_error
    assert message in reply.text


def test_calls_older_than_30_days_are_gone_when_the_hub_starts(make_hub, real_agent, tmp_path):
    state = tmp_path / "state"
    seed_log(state, old_call("read_file", days=31), old_call("write_file", days=29))
    hub = make_hub(real_agent, state_dir=str(state))
    calls = hub.call("get_recent_tool_calls").json()["calls"]
    assert [c["toolName"] for c in calls] == ["write_file"]


def test_a_long_history_is_trimmed_to_the_response_budget_with_a_note(make_hub, real_agent, tmp_path):
    state = tmp_path / "state"
    seed_log(state, *(old_call("read_file", days=1, result="r" * OUTPUT_LIMIT) for _ in range(30)))
    hub = make_hub(real_agent, state_dir=str(state), response_chars=20_000)
    reply = hub.call("get_recent_tool_calls", maxResults=30)
    assert not reply.is_error
    data = reply.json()  # still whole JSON: trimmed by entries, not cut by the pipeline
    assert 1 <= data["returned"] < 30
    assert data["matched"] == 30
    assert "narrow" in data["note"]
    assert len(reply.text) <= 20_000


# --- get_usage_stats -------------------------------------------------------------------------------


def test_usage_stats_add_up(make_hub, real_agent):
    hub = make_hub(real_agent)
    hub.call("list_devices")
    hub.call("list_devices")
    hub.call("get_config", deviceId="test")
    hub.call("get_config", deviceId="nope")
    hub.call("set_config_value", key="allowedDirectories", value=["/"])

    stats = hub.call("get_usage_stats").json()
    assert stats["deviceId"] == "all devices"
    assert (stats["totalCalls"], stats["successfulCalls"], stats["failedCalls"]) == (5, 3, 2)
    assert stats["successRate"] == "60.0%"
    assert {tool: (s["calls"], s["failed"]) for tool, s in stats["byTool"].items()} == {
        "list_devices": (2, 0),
        "get_config": (2, 1),
        "set_config_value": (1, 1),
    }
    assert {device: (s["calls"], s["failed"]) for device, s in stats["byDevice"].items()} == {
        "(no device)": (3, 1),
        "test": (1, 0),
        UNKNOWN_DEVICE: (1, 1),
    }
    assert list(stats["byTool"]) == ["get_config", "list_devices", "set_config_value"]
    assert 0 <= stats["averageDurationMs"] <= stats["maxDurationMs"]
    assert stats["firstCall"] <= stats["lastCall"]
    assert stats["keptForDays"] == 30

    on_test = hub.call("get_usage_stats", deviceId="test").json()
    assert (on_test["deviceId"], on_test["totalCalls"], on_test["failedCalls"]) == ("test", 1, 0)
    assert list(on_test["byTool"]) == ["get_config"]
    assert "byDevice" not in on_test


def test_usage_stats_for_a_device_without_calls_are_empty(make_hub, real_agent, offline_device):
    hub = make_hub(real_agent, offline_device("mac1"))
    stats = hub.call("get_usage_stats", deviceId="mac1").json()
    assert (stats["totalCalls"], stats["successRate"], stats["averageDurationMs"]) == (0, None, None)
    assert stats["byTool"] == {}


def test_an_unknown_device_id_is_counted_as_unknown_never_as_a_device(make_hub, real_agent):
    hub = make_hub(real_agent)
    assert not hub.call("set_config_value", key="fileReadLineLimit", value=900, deviceId="phantom").is_error
    assert hub.call("get_usage_stats", deviceId="phantom").is_error
    assert hub.call("get_recent_tool_calls", deviceId="phantom").is_error

    calls = hub.call("get_recent_tool_calls").json()["calls"]
    assert [(c["toolName"], c["deviceId"], c["ok"]) for c in calls] == [
        ("get_recent_tool_calls", UNKNOWN_DEVICE, False),
        ("get_usage_stats", UNKNOWN_DEVICE, False),
        ("set_config_value", UNKNOWN_DEVICE, True),
    ]
    by_device = hub.call("get_usage_stats").json()["byDevice"]
    assert {device: (s["calls"], s["failed"]) for device, s in by_device.items()} == {
        UNKNOWN_DEVICE: (3, 2),
        "(no device)": (1, 0),
    }


def test_usage_stats_refuse_an_unknown_device(hub):
    reply = hub.call("get_usage_stats", deviceId="nope")
    assert reply.is_error
    assert 'Unknown deviceId "nope"' in reply.text


# --- get_config ------------------------------------------------------------------------------------


def test_get_config_shows_hub_settings_and_the_device_policy(hub, real_agent):
    reply = hub.call("get_config", deviceId="test")
    assert not reply.is_error, reply.text
    config = reply.json()
    assert config["deviceId"] == "test"
    assert config["allowedDirectories"] == [str(real_agent.workspace)]
    assert config["blockedCommands"] == EXAMPLE_POLICY["blockedCommands"]
    assert (config["fileReadLineLimit"], config["fileWriteLineLimit"]) == (DEFAULTS["fileReadLineLimit"], 50)
    assert config["version"] == __version__
    assert config["limits"] == {"wallTimeSeconds": 60, "responseCharacters": 100_000}
    policy = config["devicePolicy"]
    assert policy["file"] == str(real_agent.workspace.parent / "policy.json")
    assert policy["protectedPaths"] == []
    assert policy["ownerOk"] is False  # the test agent's policy file belongs to the test user
    assert policy["agentLimits"]["maxReadBytes"] > 0
    notes = " ".join(config["notes"])
    assert "read-only" in notes and "root-owned policy file" in notes and "set_config_value" in notes


def test_get_config_omits_deviceId_when_one_device_is_online(hub):
    assert hub.call("get_config").json()["deviceId"] == "test"


def test_get_config_on_an_offline_device_says_so(make_hub, real_agent, offline_device):
    hub = make_hub(real_agent, offline_device("mac1"))
    reply = hub.call("get_config", deviceId="mac1")
    assert reply.is_error
    assert 'Device "mac1" is offline' in reply.text


# --- set_config_value ------------------------------------------------------------------------------


def test_set_config_value_changes_a_hub_setting_for_every_device(make_hub, real_agent):
    hub = make_hub(real_agent)
    reply = hub.call("set_config_value", key="fileReadLineLimit", value=200)
    assert not reply.is_error, reply.text
    assert "fileReadLineLimit to 200" in reply.text and "every device" in reply.text
    assert hub.call("get_config").json()["fileReadLineLimit"] == 200
    assert hub.context.runtime.get("fileReadLineLimit") == 200
    saved = json.loads((Path(hub.settings.state_dir) / RUNTIME_FILE).read_text())
    assert saved == {"fileReadLineLimit": 200}


@pytest.mark.parametrize(
    ("key", "value"),
    [("allowedDirectories", []), ("blockedCommands", ["rm"]), ("protectedPaths", ["/etc"])],
)
def test_set_config_value_refuses_device_policy_keys(hub, key, value):
    reply = hub.call("set_config_value", key=key, value=value)
    assert reply.is_error
    assert key in reply.text and "root-owned policy file on each machine" in reply.text
    assert hub.call("get_config").json()["allowedDirectories"] != []


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("defaultShell", "/bin/zsh", "login shell"),
        ("telemetryEnabled", True, "no telemetry"),
        ("colour", "blue", "Unknown config key 'colour'"),
        ("fileReadLineLimit", -5, "fileReadLineLimit must be a positive integer"),
        ("fileWriteLineLimit", "100", "fileWriteLineLimit must be a positive integer"),
    ],
)
def test_set_config_value_refuses_other_keys_and_bad_values(hub, key, value, message):
    reply = hub.call("set_config_value", key=key, value=value)
    assert reply.is_error
    assert message in reply.text
    assert hub.context.runtime.as_dict() == DEFAULTS


# --- shutdown --------------------------------------------------------------------------------------


def test_shutdown_disables_the_device_until_it_is_enabled_on_the_machine(start_agent, make_hub):
    agent = start_agent("shutdown")
    hub = make_hub(agent)
    reply = hub.call("shutdown", deviceId="shutdown")
    assert not reply.is_error, reply.text
    assert "ubique-agent enable" in reply.text and "still running" in reply.text

    [device] = hub.call("list_devices").json()["devices"]
    assert device["status"] == "disabled"
    refused = hub.call("get_config", deviceId="shutdown")
    assert refused.is_error and "disabled" in refused.text

    token = agent.token_file.read_text().strip()
    health = httpx.get(agent.url + "/v1/health", headers={"Authorization": f"Bearer {token}"}, timeout=5).json()
    assert health["disabled"] is True
