"""Enrolling more than one machine: separate tokens, a device that sleeps, a device that refuses the hub.

The Macs cannot be reached from here, so these tests stand in for them with temporary agents on this
host, called through MCP the way Claude calls the hub:

- a device that answers nothing (SIGSTOP, then SIGCONT) is a laptop that went to sleep and woke up;
- an agent whose allowed_sources leave out the hub's address is a Mac whose source rule is wrong;
- a hub that holds one device's token for another is a token file copied to the wrong name.

What only a real Mac can show (the privacy grant, a real sleep, the LaunchAgent) needs a real Mac:
agent/deploy/macos/INSTALL.md says what to try.
"""

import os
import signal
import time
from pathlib import Path

import httpx
import pytest

from test_processes import started_pid
from ubique_hub.registry import HEALTH_TIMEOUT_S, DeviceState

POLL_S = 1.0
"""The poll interval the sleep tests give the hub (the installed hub uses 30 s)."""
SLACK_S = 2.0
"""Scheduling slack on top of the timeouts the registry promises."""


@pytest.fixture
def mac1(start_agent):
    return start_agent("mac1")


@pytest.fixture
def mac2(start_agent):
    return start_agent("mac2")


def mac(agent, **fields):
    """The agent as a Mac's devices.yaml entry. The agent still reports the OS of this host."""
    return agent.device_entry(os="darwin", **fields)


def health(agent, token_file: Path | None = None) -> httpx.Response:
    token = (token_file or agent.token_file).read_text().strip()
    return httpx.get(agent.url + "/v1/health", headers={"Authorization": f"Bearer {token}"}, timeout=5)


def tokens(*agents) -> list[str]:
    return [agent.token_file.read_text().strip() for agent in agents]


def freeze(agent) -> None:
    """A sleeping laptop answers nothing: its sockets stay open, and no one reads them."""
    os.kill(agent.process.pid, signal.SIGSTOP)


def thaw(agent) -> None:
    os.kill(agent.process.pid, signal.SIGCONT)


def wait_for(condition, seconds: float) -> float:
    """Seconds it took for condition() to hold; fails when it takes longer than `seconds`."""
    started = time.monotonic()
    while not condition():
        if time.monotonic() - started > seconds:
            pytest.fail(f"still not true after {seconds:g} s")
        time.sleep(0.05)
    return time.monotonic() - started


def timed(call):
    started = time.monotonic()
    reply = call()
    return reply, time.monotonic() - started


def every_text_the_hub_produced(hub, caplog, *replies) -> str:
    """The replies, the log, the audit as Claude reads it and every file in the state directory."""
    audit = hub.call("get_recent_tool_calls", maxResults=100)
    files = [path.read_bytes().decode("latin-1") for path in Path(hub.settings.state_dir).iterdir() if path.is_file()]
    return "\n".join([*(r.text for r in replies), audit.text, caplog.text, *files])


# --- two devices, two tokens ----------------------------------------------------------------------


def test_two_devices_with_their_own_tokens_are_listed_online_with_what_each_agent_reports(make_hub, mac1, mac2):
    assert tokens(mac1)[0] != tokens(mac2)[0]
    hub = make_hub(mac(mac1), mac(mac2))
    data = hub.call("list_devices").json()
    by_id = {d["id"]: d for d in data["devices"]}
    assert list(by_id) == ["mac1", "mac2"]
    assert data["online"] == 2
    assert "deviceId is required" in data["guidance"]
    for agent in (mac1, mac2):
        reported = health(agent).json()
        listed = by_id[agent.device_id]
        assert listed["status"] == "online"
        assert (listed["os"], listed["arch"], listed["agentVersion"]) == (
            reported["os"],
            reported["arch"],
            reported["version"],
        )
        assert listed["os"] != "darwin", "list_devices shows what the agent reports, not the yaml hint"
        assert listed["address"] == f"{agent.host}:{agent.port}"


def test_each_call_goes_to_the_agent_its_device_id_names(make_hub, mac1, mac2):
    (mac1.workspace / "who.txt").write_text("this is the mac1\n")
    (mac2.workspace / "who.txt").write_text("this is the mac2\n")
    hub = make_hub(mac(mac1), mac(mac2))

    assert "this is the mac1" in hub.call("read_file", path=str(mac1.workspace / "who.txt"), deviceId="mac1").text
    assert "this is the mac2" in hub.call("read_file", path=str(mac2.workspace / "who.txt"), deviceId="mac2").text

    elsewhere = hub.call("read_file", path=str(mac1.workspace / "who.txt"), deviceId="mac2")
    assert elsewhere.is_error
    assert elsewhere.text.startswith('Device "mac2": denied by policy')

    ran = hub.call("start_process", command="echo from-here", deviceId="mac2")
    assert 'on device "mac2"' in ran.text and "from-here" in ran.text


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [("list_directory", {"path": "/"}), ("start_process", {"command": "true"}), ("start_search", {"path": "/", "pattern": "x"})],
)
def test_a_call_that_needs_a_device_is_refused_without_a_device_id_when_two_are_online(make_hub, mac1, mac2, tool, arguments):
    hub = make_hub(mac(mac1), mac(mac2))
    reply = hub.call(tool, **arguments)
    assert reply.is_error
    assert reply.text.startswith("deviceId is required because 2 devices are online (mac1, mac2).")


# --- separate credentials -------------------------------------------------------------------------


def test_a_hub_holding_another_devices_token_is_refused_by_that_device_and_says_so(make_hub, mac1, mac2, caplog):
    mixed_up = mac(mac2, _token_file=mac1.token_file)
    assert health(mac2, mac1.token_file).status_code == 401
    assert health(mac2, mac1.token_file).json()["error"]["code"] == "unauthorized"
    hub = make_hub(mac(mac1), mixed_up)

    listed = hub.call("list_devices")
    data = listed.json()
    by_id = {d["id"]: d for d in data["devices"]}
    assert by_id["mac1"]["status"] == "online"
    assert by_id["mac2"]["status"] == "offline"
    assert "token" in by_id["mac2"]["error"] and "credential" in by_id["mac2"]["error"]

    refused = hub.call("read_file", path=str(mac2.workspace), deviceId="mac2")
    assert refused.is_error
    assert refused.text.startswith('Device "mac2" is offline')
    assert "token" in refused.text and "credential" in refused.text

    still_works = hub.call("list_directory", path=str(mac1.workspace))
    assert not still_works.is_error, "with mac2 refused, mac1 is the only device online, so deviceId may be left out"

    text = every_text_the_hub_produced(hub, caplog, listed, refused, still_works)
    for token in tokens(mac1, mac2):
        assert token not in text


# --- a device that goes to sleep ------------------------------------------------------------------


def test_a_sleeping_device_goes_offline_within_the_timeouts_and_comes_back_with_its_session(make_hub, mac1, mac2):
    (mac1.workspace / "who.txt").write_text("mac1\n")
    hub = make_hub(mac(mac1), mac(mac2), poll_interval_s=POLL_S)
    registry = hub.context.registry
    boot = registry.status("mac2").boot_id
    assert boot and boot == health(mac2).json()["bootId"]
    pid = started_pid(hub.call("start_process", command="python3 -i", deviceId="mac2"))
    assert not hub.call("interact_with_process", pid=pid, input="kept = 'from before the sleep'", deviceId="mac2").is_error
    freeze(mac2)
    try:
        noticed = wait_for(lambda: registry.status("mac2").state is DeviceState.OFFLINE, POLL_S + HEALTH_TIMEOUT_S + SLACK_S)
        assert noticed <= POLL_S + HEALTH_TIMEOUT_S + SLACK_S

        listed, took = timed(lambda: hub.call("list_devices"))
        data = listed.json()
        by_id = {d["id"]: d for d in data["devices"]}
        assert took < HEALTH_TIMEOUT_S + SLACK_S, "list_devices waits for the sleeper only as long as the health timeout"
        assert (by_id["mac1"]["status"], by_id["mac2"]["status"], data["online"]) == ("online", "offline", 1)
        assert by_id["mac2"]["lastSeen"] != "never"
        assert "no reply within" in by_id["mac2"]["error"]

        reply, took = timed(lambda: hub.call("list_directory", path=str(mac2.workspace), deviceId="mac2"))
        assert reply.is_error and took < HEALTH_TIMEOUT_S + SLACK_S
        assert reply.text.startswith('Device "mac2" is offline (last seen 20')
        assert "Devices: mac1 (online), mac2 (offline)" in reply.text

        asleep = hub.call("read_process_output", pid=pid, timeout_ms=200)
        assert asleep.is_error and 'Device "mac2" is offline' in asleep.text

        other, took = timed(lambda: hub.call("read_file", path=str(mac1.workspace / "who.txt"), deviceId="mac1"))
        assert not other.is_error and "mac1" in other.text and took < SLACK_S
        assert not hub.call("list_directory", path=str(mac1.workspace)).is_error, "mac1 is the only one online"
    finally:
        thaw(mac2)

    woke = wait_for(lambda: registry.status("mac2").online, POLL_S + HEALTH_TIMEOUT_S + SLACK_S)
    assert woke <= POLL_S + HEALTH_TIMEOUT_S + SLACK_S
    assert registry.status("mac2").boot_id == boot, "a sleep is not a restart"
    assert {d["id"]: d["status"] for d in hub.call("list_devices").json()["devices"]} == {"mac1": "online", "mac2": "online"}
    again = hub.call("interact_with_process", pid=pid, input="print(kept)")
    assert not again.is_error, again.text
    assert "from before the sleep" in again.text
    hub.call("force_terminate", pid=pid)


# --- an agent that refuses the hub's address ------------------------------------------------------


def test_an_agent_that_does_not_accept_the_hubs_address_is_refused_with_403_and_the_hub_says_why(
    make_hub, mac1, start_agent, caplog
):
    walled = start_agent("mac2", allowed_sources=["10.255.255.1"])
    direct = health(walled)
    assert direct.status_code == 403
    assert direct.json()["error"]["code"] == "source_not_allowed"
    hub = make_hub(mac(mac1), mac(walled))

    listed = hub.call("list_devices")
    by_id = {d["id"]: d for d in listed.json()["devices"]}
    assert by_id["mac2"]["status"] == "offline"
    assert "allowed_sources" in by_id["mac2"]["error"] and "not allowed" in by_id["mac2"]["error"]

    refused = hub.call("list_directory", path=str(walled.workspace), deviceId="mac2")
    assert refused.is_error
    assert refused.text.startswith('Device "mac2" is offline')
    assert "allowed_sources" in refused.text

    assert not hub.call("list_directory", path=str(mac1.workspace)).is_error
    text = every_text_the_hub_produced(hub, caplog, listed, refused)
    for token in tokens(mac1, walled):
        assert token not in text
