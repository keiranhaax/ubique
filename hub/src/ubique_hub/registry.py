"""The device registry: which devices are online, what they run, and which one a call goes to.

The registry polls every device's `GET /v1/health` concurrently each poll interval, with a short
timeout. `resolve()` applies Desktop Commander's rule: deviceId may be omitted only when exactly one
device is online. Errors list every device with its state so Claude can pick one.

A device is online when its agent answers health with the configured device id and is not disabled
(remote access turned off with shutdown). An agent that answers with another id is treated as offline:
the address in devices.yaml points at the wrong machine.
"""

import asyncio
import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from ubique_hub.agent_client import AgentClient
from ubique_hub.devices import Device
from ubique_hub.errors import AgentAuthError, DeviceSelectionError, HubError

HEALTH_TIMEOUT_S = 3.0

log = logging.getLogger(__name__)


class DeviceState(StrEnum):
    UNKNOWN = "unknown"
    """Not checked yet (the hub just started)."""
    ONLINE = "online"
    OFFLINE = "offline"
    DISABLED = "disabled"
    """The agent answers but remote access was turned off with shutdown."""


@dataclass(frozen=True)
class DeviceStatus:
    device: Device
    state: DeviceState = DeviceState.UNKNOWN
    last_seen: datetime | None = None
    """When the agent last answered health (UTC)."""
    last_checked: datetime | None = None
    os: str | None = None
    arch: str | None = None
    hostname: str | None = None
    version: str | None = None
    boot_id: str | None = None
    """Changes on every agent restart; process sessions belong to one boot."""
    env_captured: bool | None = None
    """False when the agent could not capture the login-shell environment (PATH may be short)."""
    error: str | None = None
    """Why the device is not online, from the last check or failed call."""

    @property
    def online(self) -> bool:
        return self.state is DeviceState.ONLINE

    def label(self) -> str:
        return f"{self.device.id} ({self.state})"


def apply_health(status: DeviceStatus, health: Mapping[str, Any], now: datetime) -> DeviceStatus:
    """The status after a health reply."""
    state, error = _state_from_health(status.device, health)
    return replace(
        status,
        state=state,
        last_seen=now,
        last_checked=now,
        os=health.get("os"),
        arch=health.get("arch"),
        hostname=health.get("hostname"),
        version=health.get("version"),
        boot_id=health.get("bootId"),
        env_captured=health.get("envCaptured"),
        error=error,
    )


def _state_from_health(device: Device, health: Mapping[str, Any]) -> tuple[DeviceState, str | None]:
    reported = health.get("deviceId")
    if reported != device.id:
        return DeviceState.OFFLINE, (
            f'the agent at {device.address}:{device.port} reports device id "{reported}"; '
            "fix the address in devices.yaml"
        )
    if health.get("disabled"):
        return DeviceState.DISABLED, (
            "remote access was turned off with shutdown; run 'ubique-agent enable' on the device itself"
        )
    return DeviceState.ONLINE, None


def apply_failure(status: DeviceStatus, error: str, now: datetime) -> DeviceStatus:
    """The status after a failed health check or a failed call: offline, other facts kept."""
    return replace(status, state=DeviceState.OFFLINE, last_checked=now, error=error)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def format_time(moment: datetime | None) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ") if moment else "never"


class Registry:
    def __init__(
        self,
        clients: Iterable[AgentClient],
        *,
        poll_interval_s: float,
        health_timeout_s: float = HEALTH_TIMEOUT_S,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        self._clients = {c.device.id: c for c in clients}
        self._status = {device_id: DeviceStatus(c.device) for device_id, c in self._clients.items()}
        self.poll_interval_s = poll_interval_s
        self.health_timeout_s = health_timeout_s
        self._clock = clock

    @property
    def devices(self) -> tuple[Device, ...]:
        return tuple(c.device for c in self._clients.values())

    def statuses(self) -> list[DeviceStatus]:
        """Every device's status, in devices.yaml order."""
        return list(self._status.values())

    def status(self, device_id: str) -> DeviceStatus:
        return self._status[device_id]

    def client(self, device_id: str) -> AgentClient:
        return self._clients[device_id]

    async def check(self, device_id: str, timeout_s: float | None = None) -> DeviceStatus:
        """Ask one device for its health now and record the answer."""
        client = self._clients[device_id]
        try:
            health = await client.health(timeout_s=timeout_s or self.health_timeout_s)
        except HubError as e:
            self._status[device_id] = apply_failure(self._status[device_id], _reason(e), self._clock())
        else:
            self._status[device_id] = apply_health(self._status[device_id], health, self._clock())
        return self._status[device_id]

    async def poll_once(self, timeout_s: float | None = None) -> None:
        """Check every device concurrently."""
        await asyncio.gather(*(self.check(device_id, timeout_s) for device_id in self._clients))

    async def run(self) -> None:
        """Poll forever, one round each poll interval. Cancel the task to stop it."""
        while True:
            await asyncio.sleep(self.poll_interval_s)
            try:
                await self.poll_once()
            except Exception:
                log.exception("device poll failed")

    def mark_unreachable(self, device_id: str, error: str) -> None:
        """Record a failed call to the device; the next successful check brings it back."""
        if device_id in self._status:
            self._status[device_id] = apply_failure(self._status[device_id], error, self._clock())

    def resolve(self, device_id: str | None) -> Device:
        """The device a call goes to. deviceId may be omitted (None or "") only when exactly one
        device is online. Raises DeviceSelectionError, listing the devices, otherwise."""
        if not device_id:
            return self._only_online()
        status = self._status.get(device_id)
        if status is None:
            raise DeviceSelectionError(f'Unknown deviceId "{device_id}". {self._summary()}')
        if not status.online:
            raise DeviceSelectionError(f"{_not_online(status)} {self._summary()}")
        return status.device

    async def acquire(self, device_id: str | None) -> Device:
        """resolve(), but first re-check a named device that is not online, so a machine that just
        woke up works without waiting for the next poll."""
        if device_id and device_id in self._status and not self._status[device_id].online:
            await self.check(device_id)
        return self.resolve(device_id)

    async def aclose(self) -> None:
        await asyncio.gather(*(c.aclose() for c in self._clients.values()))

    def _only_online(self) -> Device:
        online = [s for s in self._status.values() if s.online]
        if len(online) == 1:
            return online[0].device
        if not online:
            raise DeviceSelectionError(f"No device is online. {self._summary()}")
        names = ", ".join(s.device.id for s in online)
        raise DeviceSelectionError(
            f"deviceId is required because {len(online)} devices are online ({names}). {self._summary()}"
        )

    def _summary(self) -> str:
        listed = ", ".join(s.label() for s in self._status.values())
        return f"Devices: {listed}. Call list_devices for details."


def _not_online(status: DeviceStatus) -> str:
    name = f'Device "{status.device.id}"'
    if status.state is DeviceState.UNKNOWN:
        return f"{name} has not been checked yet; try again in a moment."
    if status.state is DeviceState.DISABLED:
        return f"{name} is disabled: {status.error}."
    seen = "never answered" if status.last_seen is None else f"last seen {format_time(status.last_seen)}"
    return f"{name} is offline ({seen}; {status.error})."


def _reason(error: HubError) -> str:
    """Why a check or call failed, as shown in list_devices and in the offline message. An agent that
    refuses the hub (a wrong token, a source it does not accept) is a setup fault, so its fix goes with it."""
    message = getattr(error, "agent_message", None) or str(error)
    return f"{message}. {error.hint}" if isinstance(error, AgentAuthError) else message
