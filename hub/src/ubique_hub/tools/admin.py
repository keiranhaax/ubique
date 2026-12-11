"""Config, history and device-control tools: get_config, set_config_value, get_recent_tool_calls,
get_usage_stats and shutdown.

get_config and shutdown run on the selected device. The other three are hub tools: settings are hub-wide,
and history and stats come from the hub's audit log, where deviceId is a filter (omitted: every device).
"""

import json
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from ubique_hub import __version__
from ubique_hub.audit import RETENTION, CallPage, CallQuery, StoredCall, UsageRow
from ubique_hub.errors import AgentProtocolError, ToolInputError
from ubique_hub.files_common import whole_number
from ubique_hub.tools import ToolCall, tool

DEFAULT_MAX_RESULTS = 50
HISTORY_RESERVE = 2000
"""Characters of the response budget kept for the history's summary fields and JSON layout."""
NO_DEVICE = "(no device)"
"""How get_usage_stats labels calls that ran on no device (list_devices, failed device selection)."""

POLICY_KEYS = ("allowedDirectories", "blockedCommands", "protectedPaths")
REFUSED_KEYS = {
    **{
        key: (
            f"{key} cannot be set through Ubique: it is device policy, which lives in the root-owned policy "
            "file on each machine (get_config shows its path). Change it there with sudo, then restart that "
            "device's ubique-agent."
        )
        for key in POLICY_KEYS
    },
    "defaultShell": (
        "defaultShell cannot be set through Ubique: each device's agent runs commands in its user's login "
        "shell, chosen by `shell` in the agent's own config file on that machine."
    ),
    "telemetryEnabled": "Ubique sends no telemetry, so there is nothing to turn on or off.",
}


def format_moment(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# --- get_config ------------------------------------------------------------------------------------


@tool("get_config")
async def get_config(call: ToolCall) -> str:
    assert call.device is not None
    reply = await call.client.policy(call.budget)
    hub = {
        **call.hub.runtime.as_dict(),
        "version": __version__,
        "limits": {
            "wallTimeSeconds": call.hub.settings.budgets.wall_time_s,
            "responseCharacters": call.hub.settings.budgets.response_chars,
        },
    }
    return json.dumps(config_view(call.device.id, hub, reply), indent=2)


def config_view(device_id: str, hub: Mapping[str, Any], reply: Mapping[str, Any]) -> dict[str, Any]:
    """get_config's answer: the device's policy (read-only) around the hub's settings."""
    policy = reply.get("policy")
    if not isinstance(policy, dict):
        raise AgentProtocolError(device_id, "its policy reply has no policy object")
    allowed = policy.get("allowedDirectories") or []
    view = {
        "deviceId": device_id,
        "blockedCommands": policy.get("blockedCommands") or [],
        "allowedDirectories": allowed,
        **hub,
        "devicePolicy": {
            "file": reply.get("file"),
            "ownerOk": reply.get("ownerOk"),
            "protectedPaths": policy.get("protectedPaths") or [],
            "home": reply.get("home"),
            "agentLimits": reply.get("limits") or {},
        },
    }
    return view | {"notes": config_notes(device_id, allowed)}


def config_notes(device_id: str, allowed: Sequence[str]) -> list[str]:
    notes = [
        f"blockedCommands, allowedDirectories and devicePolicy are read-only: they come from the root-owned "
        f"policy file on {device_id} (devicePolicy.file). Change them on that machine and restart its ubique-agent.",
        "fileReadLineLimit and fileWriteLineLimit are hub settings shared by every device; change them with "
        "set_config_value.",
    ]
    if not allowed:
        notes.append("allowedDirectories is empty: the agent can reach every path its user can.")
    return notes


# --- set_config_value ------------------------------------------------------------------------------


@tool("set_config_value", on_device=False)
async def set_config_value(call: ToolCall) -> str:
    key, value = call.arguments["key"], call.arguments["value"]
    if key in REFUSED_KEYS:
        raise ToolInputError(REFUSED_KEYS[key])
    call.hub.runtime.set(key, value)
    settings = json.dumps(call.hub.runtime.as_dict())
    return (
        f"Set {key} to {call.hub.runtime.get(key)!r}. This is a hub setting: it applies to every device.\n"
        f"Hub settings now: {settings}"
    )


# --- get_recent_tool_calls -------------------------------------------------------------------------


@tool("get_recent_tool_calls", on_device=False)
async def get_recent_tool_calls(call: ToolCall) -> str:
    query = call_query(call.arguments, enrolled(call))
    page = await call.hub.audit.recent(query)
    return render_calls(page, call.budget.response_chars - HISTORY_RESERVE)


def enrolled(call: ToolCall) -> list[str]:
    return [device.id for device in call.hub.registry.devices]


def known_device(device_id: str | None, devices: Sequence[str]) -> str | None:
    """The deviceId to filter on (None for every device); ToolInputError for one not enrolled."""
    if not device_id:
        return None
    if device_id not in devices:
        raise ToolInputError(f'Unknown deviceId "{device_id}". Enrolled devices: {", ".join(devices)}.')
    return device_id


def parse_since(text: str) -> datetime:
    """An ISO 8601 date-time; one without a zone is taken as UTC."""
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        example = "2026-12-02T15:04:05Z"
        raise ToolInputError(f"since must be an ISO 8601 date-time such as {example}, not {text!r}") from None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def call_query(arguments: Mapping[str, Any], devices: Sequence[str]) -> CallQuery:
    since = arguments.get("since")
    return CallQuery(
        limit=whole_number("maxResults", arguments.get("maxResults", DEFAULT_MAX_RESULTS)),
        tool=arguments.get("toolName") or None,
        device_id=known_device(arguments.get("deviceId"), devices),
        since=parse_since(since) if since else None,
    )


def describe_call(stored: StoredCall) -> dict[str, Any]:
    return {
        "timestamp": format_moment(stored.timestamp),
        "toolName": stored.tool,
        "deviceId": stored.device_id,
        "ok": stored.ok,
        "durationMs": stored.duration_ms,
        "arguments": stored.arguments,
        "output": stored.result,
    }


def _rendered_size(entry: Mapping[str, Any]) -> int:
    """Characters an entry takes inside the history's JSON (two more spaces of indent per line)."""
    text = json.dumps(entry, indent=1, ensure_ascii=False)
    return len(text) + 2 * text.count("\n") + 3


def render_calls(page: CallPage, room: int) -> str:
    """The history as JSON, newest first, with as many calls as fit in room characters (at least one)."""
    entries: list[dict[str, Any]] = []
    used = 0
    for stored in page.calls:
        entry = describe_call(stored)
        size = _rendered_size(entry)
        if entries and used + size > room:
            break
        entries.append(entry)
        used += size
    data: dict[str, Any] = {"calls": entries, "returned": len(entries), "matched": page.matched}
    if len(entries) < len(page.calls):
        data["note"] = (
            f"Only the newest {len(entries)} of the {len(page.calls)} calls asked for fit in one response; "
            "narrow the query with toolName, deviceId or since to see the others."
        )
    return json.dumps(data, indent=1, ensure_ascii=False)


# --- get_usage_stats -------------------------------------------------------------------------------


@tool("get_usage_stats", on_device=False)
async def get_usage_stats(call: ToolCall) -> str:
    device_id = known_device(call.arguments.get("deviceId"), enrolled(call))
    rows = await call.hub.audit.usage()
    return json.dumps(usage_report(rows, device_id), indent=2)


def usage_report(rows: Sequence[UsageRow], device_id: str | None) -> dict[str, Any]:
    """Totals, per tool and (for every device) per device, over what the audit log keeps."""
    chosen = [row for row in rows if device_id is None or row.device_id == device_id]
    report: dict[str, Any] = {"deviceId": device_id or "all devices", **totals(chosen)}
    report["byTool"] = grouped(chosen, lambda row: row.tool)
    if device_id is None:
        report["byDevice"] = grouped(chosen, lambda row: row.device_id or NO_DEVICE)
    report["keptForDays"] = RETENTION.days
    return report


def totals(rows: Sequence[UsageRow]) -> dict[str, Any]:
    calls = sum(row.calls for row in rows)
    failed = sum(row.failed for row in rows)
    if not calls:
        empty = ("successRate", "averageDurationMs", "maxDurationMs", "firstCall", "lastCall")
        return {"totalCalls": 0, "successfulCalls": 0, "failedCalls": 0} | dict.fromkeys(empty)
    return {
        "totalCalls": calls,
        "successfulCalls": calls - failed,
        "failedCalls": failed,
        "successRate": f"{100 * (calls - failed) / calls:.1f}%",
        "averageDurationMs": round(sum(row.total_ms for row in rows) / calls),
        "maxDurationMs": max(row.max_ms for row in rows),
        "firstCall": format_moment(min(row.first for row in rows)),
        "lastCall": format_moment(max(row.last for row in rows)),
    }


def grouped(rows: Sequence[UsageRow], key: Callable[[UsageRow], str]) -> dict[str, dict[str, int]]:
    """Calls, failures and durations per key, the busiest first."""
    groups: dict[str, list[UsageRow]] = defaultdict(list)
    for row in rows:
        groups[key(row)].append(row)
    stats = {name: group_stats(members) for name, members in groups.items()}
    return dict(sorted(stats.items(), key=lambda item: (-item[1]["calls"], item[0])))


def group_stats(rows: Sequence[UsageRow]) -> dict[str, int]:
    calls = sum(row.calls for row in rows)
    return {
        "calls": calls,
        "failed": sum(row.failed for row in rows),
        "averageDurationMs": round(sum(row.total_ms for row in rows) / calls),
        "maxDurationMs": max(row.max_ms for row in rows),
    }


# --- shutdown --------------------------------------------------------------------------------------


def confirm_disabled(device_id: str, reply: Mapping[str, Any]) -> None:
    """The agent answers shutdown with {"disabled": true}; anything else means it may still be on."""
    if reply.get("disabled") is not True:
        raise AgentProtocolError(device_id, "it did not confirm that remote access is off")


@tool("shutdown")
async def shutdown(call: ToolCall) -> str:
    assert call.device is not None
    confirm_disabled(call.device.id, await call.client.shutdown(call.budget))
    await call.hub.registry.check(call.device.id)
    return (
        f'Remote access to device "{call.device.id}" is now off. Its agent ended the process and search '
        "sessions it was running, and no tool can reach the device until the user runs "
        "`ubique-agent enable` on that computer. The computer itself is still running."
    )
