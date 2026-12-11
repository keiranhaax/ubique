"""The hub end to end, through MCP Streamable HTTP, against real temporary agents."""

import subprocess

import httpx
import pytest

from ubique_hub.tools import ToolCall, ToolSpec, reference_tools

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


# --- the secret header -----------------------------------------------------------------------------


def post_initialize(hub, headers: dict[str, str]) -> httpx.Response:
    return httpx.post(hub.url, json=INITIALIZE, headers=MCP_HEADERS | headers, timeout=10)


def test_a_request_with_the_secret_is_served(hub):
    response = post_initialize(hub, hub.headers)
    assert response.status_code == 200
    assert response.json()["result"]["serverInfo"]["name"] == "ubique-hub"


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-Ubique-Hub-Secret": "wrong"}, {"X-Ubique-Hub-Secret": ""}, {"Authorization": "Bearer x"}],
    ids=["missing", "wrong", "empty", "other-header"],
)
def test_a_request_without_the_right_secret_is_refused(hub, headers):
    response = post_initialize(hub, headers)
    assert response.status_code == 403
    assert response.json() == {"error": "forbidden"}


def test_a_repeated_secret_header_is_refused(hub):
    name = hub.settings.secret_header
    headers = httpx.Headers([(name, hub.secret), (name, hub.secret)] + list(MCP_HEADERS.items()))
    response = httpx.post(hub.url, json=INITIALIZE, headers=headers, timeout=10)
    assert response.status_code == 403


def test_other_paths_are_refused_too_without_the_secret(hub):
    assert httpx.get(hub.url.replace("/mcp", "/elsewhere"), timeout=10).status_code == 403
    assert httpx.get(hub.url.replace("/mcp", "/elsewhere"), headers=hub.headers, timeout=10).status_code == 404


@pytest.mark.anyio
async def test_an_mcp_client_with_a_wrong_secret_gets_nothing(hub):
    with pytest.raises(Exception):
        async with hub.client(headers={hub.settings.secret_header: "nope"}) as session:
            await session.list_tools()


# --- protocol -------------------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_both_protocol_eras_work_without_session_state(hub, mode):
    async with hub.client(mode=mode) as session:
        tools = (await session.list_tools()).tools
        assert "list_devices" in [tool.name for tool in tools]
        result = await session.call_tool("list_devices", {})
    assert not result.is_error


def test_an_unknown_tool_is_a_tool_error(hub):
    reply = hub.call("who_am_i")
    assert reply.is_error
    assert "Unknown tool 'who_am_i'" in reply.text


def test_the_unknown_tool_reply_fits_the_response_budget_and_still_lists_the_tools(make_hub, real_agent):
    hub = make_hub(real_agent, response_chars=1000)
    reply = hub.call("n" * 20_000)
    assert reply.is_error
    assert len(reply.text) <= 1000
    assert reply.text.startswith("Unknown tool 'nnnn")
    assert "This hub serves: " in reply.text and "list_devices" in reply.text


def test_the_instructions_say_how_calls_pick_their_device(hub):
    instructions = post_initialize(hub, hub.headers).json()["result"]["instructions"]
    assert "it may be omitted only when exactly one device is online" in instructions
    assert "pid" in instructions and "sessionId" in instructions
    assert "goes to the device that runs it without deviceId" in instructions


def test_a_device_id_nobody_enrolled_does_not_become_a_device_in_the_usage_stats(make_hub, real_agent):
    hub = make_hub(real_agent)
    reply = hub.call("set_config_value", key="fileReadLineLimit", value=900, deviceId="phantom")
    assert not reply.is_error
    usage = hub.call("get_usage_stats").json()
    assert "phantom" not in usage["byDevice"]
    calls = hub.call("get_recent_tool_calls").json()["calls"]
    [entry] = [c for c in calls if c["toolName"] == "set_config_value"]
    assert entry["deviceId"] != "phantom"


# --- list_devices ---------------------------------------------------------------------------------


def test_list_devices_shows_the_device_online_with_os_and_version(hub, real_agent, agent_binary):
    reply = hub.call("list_devices")
    assert not reply.is_error
    data = reply.json()
    [device] = data["devices"]
    assert device["id"] == "test"
    assert device["status"] == "online"
    assert device["os"] == "linux"
    running = subprocess.run([str(agent_binary), "version"], capture_output=True, text=True, check=True)
    assert device["agentVersion"] == running.stdout.strip()
    assert device["lastSeen"].endswith("Z")
    assert device["address"] == f"{real_agent.host}:{real_agent.port}"
    assert data["online"] == 1
    assert "deviceId may be omitted" in data["guidance"]


def test_list_devices_reports_offline_devices_and_says_how_to_choose(make_hub, real_agent, offline_device, start_agent):
    second = start_agent("second")
    hub = make_hub(real_agent, second, offline_device("mac1", os="macos"))
    data = hub.call("list_devices").json()
    by_id = {d["id"]: d for d in data["devices"]}
    assert [d["id"] for d in data["devices"]] == ["test", "second", "mac1"]
    assert by_id["mac1"]["status"] == "offline"
    assert by_id["mac1"]["os"] == "macos"
    assert by_id["mac1"]["lastSeen"] == "never"
    assert "cannot reach" in by_id["mac1"]["error"]
    assert data["online"] == 2
    assert "deviceId is required" in data["guidance"] and "test, second" in data["guidance"]
    assert "pid" in data["guidance"] and "sessionId" in data["guidance"]


def test_list_devices_polls_fresh_so_a_stopped_agent_shows_offline(make_hub, start_agent):
    agent = start_agent("short-lived")
    hub = make_hub(agent)
    assert hub.call("list_devices").json()["devices"][0]["status"] == "online"
    agent.stop()
    data = hub.call("list_devices").json()
    assert data["devices"][0]["status"] == "offline"
    assert data["online"] == 0
    assert "No device is online" in data["guidance"]


# --- deviceId routing, with a probe tool standing in for the device tools ----------------


async def probe(call: ToolCall) -> str:
    """Stats the agent's workspace root: only the agent that owns it can answer."""
    info = await call.client.fs_stat(call.budget, path=call.arguments["path"])
    return f"{call.device.id}:{info['type']}"


def probe_tools() -> dict[str, ToolSpec]:
    ref = reference_tools()["get_file_info"]
    return {"get_file_info": ToolSpec(ref.name, ref.description, ref.input_schema, probe, on_device=True)}


def test_device_id_may_be_omitted_when_one_device_is_online(make_hub, real_agent, offline_device):
    hub = make_hub(real_agent, offline_device("mac1"), tools=probe_tools())
    reply = hub.call("get_file_info", path=str(real_agent.workspace))
    assert (reply.is_error, reply.text) == (False, "test:directory")


def test_device_id_is_required_when_two_devices_are_online(make_hub, real_agent, start_agent):
    second = start_agent("second-routing")
    hub = make_hub(real_agent, second, tools=probe_tools())
    reply = hub.call("get_file_info", path=str(real_agent.workspace))
    assert reply.is_error
    assert reply.text.startswith("deviceId is required because 2 devices are online (test, second-routing).")
    assert hub.call("get_file_info", path=str(second.workspace), deviceId="second-routing").text == (
        "second-routing:directory"
    )
    assert hub.call("get_file_info", path=str(real_agent.workspace), deviceId="test").text == "test:directory"


def test_an_unknown_device_id_is_a_clear_error(make_hub, real_agent, offline_device):
    hub = make_hub(real_agent, offline_device("mac1"), tools=probe_tools())
    reply = hub.call("get_file_info", path="/", deviceId="mac2")
    assert reply.is_error
    assert reply.text == 'Unknown deviceId "mac2". Devices: test (online), mac1 (offline). Call list_devices for details.'


def test_an_offline_device_is_a_clear_error(make_hub, real_agent, offline_device):
    hub = make_hub(real_agent, offline_device("mac1"), tools=probe_tools())
    reply = hub.call("get_file_info", path="/", deviceId="mac1")
    assert reply.is_error
    assert reply.text.startswith('Device "mac1" is offline (never answered; cannot reach 127.0.0.1:')
    assert reply.text.endswith("Devices: test (online), mac1 (offline). Call list_devices for details.")


def test_agent_errors_reach_claude_as_tool_errors(make_hub, real_agent):
    hub = make_hub(real_agent, tools=probe_tools())
    reply = hub.call("get_file_info", path="/etc")
    assert reply.is_error
    assert reply.text.startswith('Device "test": denied by policy: /etc is outside the allowed directories')


def test_bad_arguments_are_refused_before_reaching_the_device(make_hub, real_agent):
    hub = make_hub(real_agent, tools=probe_tools())
    reply = hub.call("get_file_info", path=7)
    assert reply.is_error
    assert reply.text == "Invalid arguments for get_file_info: path: 7 is not of type 'string'"


def test_the_hub_state_is_reachable_for_tests(hub):
    hub.poll_now()
    assert hub.context.registry.status("test").online
