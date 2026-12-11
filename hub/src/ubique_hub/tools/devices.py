"""list_devices: every enrolled device, its online state and what to pass as deviceId.

It checks every device's health right away (concurrently, with a short timeout) instead of reporting
the last poll, so a machine that just woke up or just went away shows its real state.
"""

import json
from collections.abc import Sequence
from typing import Any

from ubique_hub.registry import HEALTH_TIMEOUT_S, DeviceStatus, format_time
from ubique_hub.tools import ToolCall, tool

ENROLL_NOTE = (
    "Devices are enrolled on the hub host (devices.yaml plus the device's token); "
    "that cannot be done from a chat."
)


@tool("list_devices", on_device=False)
async def list_devices(call: ToolCall) -> str:
    timeout = min(HEALTH_TIMEOUT_S, max(0.1, call.budget.remaining_s() - 1))
    await call.hub.registry.poll_once(timeout_s=timeout)
    return render(call.hub.registry.statuses())


def render(statuses: Sequence[DeviceStatus]) -> str:
    online = [s.device.id for s in statuses if s.online]
    data = {
        "devices": [describe(s) for s in statuses],
        "online": len(online),
        "guidance": f"{guidance(online)} {ENROLL_NOTE}",
    }
    return json.dumps(data, indent=2)


def describe(status: DeviceStatus) -> dict[str, Any]:
    device = status.device
    facts: dict[str, Any] = {
        "id": device.id,
        "name": device.name,
        "status": str(status.state),
        "os": status.os or device.os,
        "arch": status.arch,
        "hostname": status.hostname,
        "agentVersion": status.version,
        "address": f"{device.address}:{device.port}",
        "lastSeen": format_time(status.last_seen),
        "envCaptured": status.env_captured,
        "error": status.error,
    }
    return {key: value for key, value in facts.items() if value is not None}


def guidance(online: list[str]) -> str:
    if len(online) == 1:
        return f"Only {online[0]} is online, so deviceId may be omitted; passing it is still clearer."
    if not online:
        return (
            "No device is online. A device is offline when it is asleep, shut down or off the tailnet; "
            "a disabled one needs 'ubique-agent enable' run on the machine itself."
        )
    return (
        f"deviceId is required while more than one device is online ({', '.join(online)}), except on calls "
        "that name a process by pid or a search by sessionId that the hub started: those go to the device "
        "that runs it."
    )
