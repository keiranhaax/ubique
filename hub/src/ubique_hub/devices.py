"""The device registry file, devices.yaml, validated once at startup.

    devices:
      - id: vps                  # required: letters, digits, '.', '_' or '-'; used as deviceId
        name: hub-host        # optional, defaults to the id
        os: linux                # optional, defaults to "unknown"; the agent reports the real OS
        address: 100.64.0.1   # required: the device's tailnet IP
        port: 47331              # optional, defaults to 47331
        credential: vps.token    # required: file name of the bearer token in the credentials dir

A credential file must exist and must not be open to its group or other users (chmod 600; a file
systemd hands the hub through LoadCredential= passes). Its content is checked when the hub reads it
(ubique_hub.credentials).
"""

import ipaddress
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ubique_hub.config import is_plain_file_name
from ubique_hub.credentials import access_problem

DEFAULT_PORT = 47331

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_REQUIRED = ("id", "address", "credential")
_OPTIONAL = ("name", "os", "port")


class DeviceFileError(Exception):
    """devices.yaml is unusable. The message names the file, the device and the problem."""


@dataclass(frozen=True)
class Device:
    id: str
    name: str
    os: str
    address: str
    port: int
    credential: str

    @property
    def base_url(self) -> str:
        host = f"[{self.address}]" if ":" in self.address else self.address
        return f"http://{host}:{self.port}"


def load_devices(path: Path, credentials_dir: Path) -> tuple[Device, ...]:
    """Read and validate devices.yaml. Raises DeviceFileError with the file name in the message."""
    try:
        data = yaml.safe_load(path.read_text())
    except OSError as e:
        raise DeviceFileError(f"{path}: cannot read the devices file ({e.strerror})") from None
    except yaml.YAMLError as e:
        raise DeviceFileError(f"{path}: this file is not valid YAML ({e})") from None
    try:
        return _parse(data, credentials_dir)
    except DeviceFileError as e:
        raise DeviceFileError(f"{path}: {e}") from None


def _parse(data: Any, credentials_dir: Path) -> tuple[Device, ...]:
    entries = data.get("devices") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise DeviceFileError("the top level must be a mapping with a 'devices' list")
    if not entries:
        raise DeviceFileError("no devices are listed")
    devices = tuple(_parse_entry(i, entry, credentials_dir) for i, entry in enumerate(entries, start=1))
    _check_unique(devices)
    return devices


def _parse_entry(index: int, entry: Any, credentials_dir: Path) -> Device:
    if not isinstance(entry, dict):
        raise DeviceFileError(f"device {index} must be a mapping")
    label = f"device {entry.get('id', index)!s}"
    try:
        return _device(entry, credentials_dir)
    except DeviceFileError as e:
        raise DeviceFileError(f"{label}: {e}") from None


def _device(entry: dict[str, Any], credentials_dir: Path) -> Device:
    _check_fields(entry)
    device = Device(
        id=_string(entry, "id"),
        name=_string(entry, "name", entry["id"]),
        os=_string(entry, "os", "unknown"),
        address=_address(entry["address"]),
        port=_port(entry.get("port", DEFAULT_PORT)),
        credential=_string(entry, "credential"),
    )
    if not _ID.match(device.id):
        raise DeviceFileError(f"id {device.id!r} must be letters, digits, '.', '_' or '-' (at most 64)")
    _check_credential(credentials_dir, device.credential)
    return device


def _check_fields(entry: dict[str, Any]) -> None:
    for key in entry:
        if key not in _REQUIRED + _OPTIONAL:
            raise DeviceFileError(f"unknown field {key!r}; fields are {', '.join(_REQUIRED + _OPTIONAL)}")
    for key in _REQUIRED:
        if key not in entry:
            raise DeviceFileError(f"missing required field {key!r}")


def _string(entry: dict[str, Any], key: str, default: str | None = None) -> str:
    value = entry.get(key, default)
    if not isinstance(value, str) or not value:
        raise DeviceFileError(f"{key} must be a string")
    return value


def _address(value: Any) -> str:
    try:
        return str(ipaddress.ip_address(str(value)))
    except ValueError:
        raise DeviceFileError(f"address {value!r} is not an IP address (use the device's tailnet IP)") from None


def _port(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise DeviceFileError("port must be an integer between 1 and 65535")
    return value


def _check_credential(credentials_dir: Path, name: str) -> None:
    if not is_plain_file_name(name):
        raise DeviceFileError(f"credential must be a plain file name inside {credentials_dir}, not {name!r}")
    path = credentials_dir / name
    if not path.is_file():
        raise DeviceFileError(f"credential file {path} does not exist")
    problem = access_problem(path)
    if problem:
        raise DeviceFileError(f"credential file {path} {problem}")


def _check_unique(devices: tuple[Device, ...]) -> None:
    seen: set[str] = set()
    for device in devices:
        if device.id in seen:
            raise DeviceFileError(f'device id "{device.id}" appears more than once')
        seen.add(device.id)
