"""devices.yaml: the enrolled machines, validated once at startup."""

import os
import re
from pathlib import Path

import pytest

from conftest import set_access_list
from ubique_hub.devices import Device, DeviceFileError, load_devices


@pytest.fixture
def creds(tmp_path: Path) -> Path:
    path = tmp_path / "creds"
    path.mkdir()
    for name in ("vps.token", "mac1.token"):
        (path / name).write_text("x" * 64)
        os.chmod(path / name, 0o600)
    return path


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "devices.yaml"
    path.write_text(text)
    return path


VALID = """
devices:
  - id: vps
    name: hub-host
    os: linux
    address: 100.64.0.1
    port: 47331
    credential: vps.token
  - id: mac1
    address: "fd7a:115c:a1e0::1"
    credential: mac1.token
"""


def test_loads_devices_in_file_order_with_defaults(tmp_path, creds):
    devices = load_devices(write(tmp_path, VALID), creds)
    assert devices == (
        Device(id="vps", name="hub-host", os="linux", address="100.64.0.1", port=47331, credential="vps.token"),
        Device(id="mac1", name="mac1", os="unknown", address="fd7a:115c:a1e0::1", port=47331, credential="mac1.token"),
    )


def test_base_url_brackets_ipv6(tmp_path, creds):
    vps, mac1 = load_devices(write(tmp_path, VALID), creds)
    assert vps.base_url == "http://100.64.0.1:47331"
    assert mac1.base_url == "http://[fd7a:115c:a1e0::1]:47331"


def entry(**fields):
    base = {"id": "vps", "address": "100.64.0.1", "credential": "vps.token"}
    base.update(fields)
    lines = [f"  - {k}: {v}" if i == 0 else f"    {k}: {v}" for i, (k, v) in enumerate(base.items())]
    return "\n".join(lines)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("devices:\n" + entry() + "\n" + entry(), 'device id "vps" appears more than once'),
        ("devices:\n" + entry(address="100.64.0"), "address '100.64.0' is not an IP address"),
        ("devices:\n" + entry(address="hub-host"), "address 'hub-host' is not an IP address"),
        ("devices:\n" + entry(port=0), "port must be an integer between 1 and 65535"),
        ("devices:\n" + entry(port="'47331'"), "port must be an integer between 1 and 65535"),
        ("devices:\n" + entry(credential="absent.token"), "credential file .*absent.token does not exist"),
        ("devices:\n" + entry(credential="../vps.token"), "credential must be a plain file name"),
        ("devices:\n" + entry(id="'bad id'"), "id 'bad id' must be letters, digits"),
        ("devices:\n" + entry(colour="red"), "unknown field 'colour'"),
        ("devices:\n  - id: vps\n    address: 100.64.0.1", "missing required field 'credential'"),
        ("devices:\n" + entry(name=3), "name must be a string"),
        ("devices: []", "no devices"),
        ("hosts: []", "top level must be a mapping with a 'devices' list"),
        ("devices: {}", "top level must be a mapping with a 'devices' list"),
        ("devices:\n  - just-a-string", "device 1 must be a mapping"),
        ("devices: [", "is not valid YAML"),
    ],
)
def test_a_bad_file_stops_startup_with_a_clear_message(tmp_path, creds, text, message):
    path = write(tmp_path, text)
    with pytest.raises(DeviceFileError, match=message) as info:
        load_devices(path, creds)
    assert str(path) in str(info.value)


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o620, 0o604])
def test_a_credential_its_group_or_other_users_can_read_or_change_is_refused(tmp_path, creds, mode):
    os.chmod(creds / "vps.token", mode)
    with pytest.raises(DeviceFileError, match=f"vps.token has mode 0{mode:o}.*chmod 600"):
        load_devices(write(tmp_path, "devices:\n" + entry()), creds)


def test_a_read_only_credential_is_accepted(tmp_path, creds):
    os.chmod(creds / "vps.token", 0o400)
    assert load_devices(write(tmp_path, "devices:\n" + entry()), creds)[0].credential == "vps.token"


def test_a_credential_whose_access_list_lets_another_user_in_is_refused(tmp_path, creds):
    set_access_list(creds / "vps.token", users=[(os.geteuid() + 1, 4)])
    with pytest.raises(DeviceFileError, match="vps.token has an access list"):
        load_devices(write(tmp_path, "devices:\n" + entry()), creds)


def test_the_example_devices_file_is_valid(creds):
    example = Path(__file__).parents[1] / "deploy" / "devices.example.yaml"
    [vps] = load_devices(example, creds)
    assert (vps.id, vps.address, vps.port, vps.credential) == ("vps", "100.64.0.1", 47331, "vps.token")


def test_the_machines_of_the_plan_are_valid_once_their_example_entries_are_enabled(tmp_path, creds):
    """Enabling an entry means taking the leading "# " off its lines (INSTALL.md, "Adding a device"). The
    os is what the agent will report, so the offline row and the online row of list_devices agree."""
    example = Path(__file__).parents[1] / "deploy" / "devices.example.yaml"
    for name in ("mac2.token", "linux1.token"):
        (creds / name).write_text("x" * 64)
        os.chmod(creds / name, 0o600)
    enabled = re.sub(r"(?m)^  # ", "  ", example.read_text())
    devices = load_devices(write(tmp_path, enabled), creds)
    assert [(d.id, d.name, d.os, d.address, d.port, d.credential) for d in devices] == [
        ("vps", "hub-host", "linux", "100.64.0.1", 47331, "vps.token"),
        ("mac1", "example-mac1", "darwin", "100.64.0.2", 47331, "mac1.token"),
        ("mac2", "example-mac2", "darwin", "100.64.0.3", 47331, "mac2.token"),
        ("linux1", "example-linux", "linux", "100.64.0.4", 47331, "linux1.token"),
    ]


def test_a_missing_devices_file_is_reported(tmp_path, creds):
    with pytest.raises(DeviceFileError, match="cannot read"):
        load_devices(tmp_path / "absent.yaml", creds)
