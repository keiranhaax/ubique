"""The call pipeline every tool call goes through: arguments, device, budget, errors, audit.

These call run_tool directly with tool specs made for the test; test_server.py covers the same
pipeline end to end through MCP.
"""

import asyncio
import logging
import time

import httpx
import mcp_types as t
import pytest

from conftest import closed_port
from ubique_hub.agent_client import AgentClient
from ubique_hub.audit import CallRecord
from ubique_hub.config import Budgets, load_settings
from ubique_hub.context import HubContext
from ubique_hub.credentials import HIDDEN, SecretFilter
from ubique_hub.devices import Device
from ubique_hub.errors import ToolInputError
from ubique_hub.pipeline import UNKNOWN_DEVICE, run_tool
from ubique_hub.registry import DeviceState, Registry
from ubique_hub.runtime_config import RuntimeConfig
from ubique_hub.tools import ToolCall, ToolSpec, reference_tools
from ubique_hub.tools.devices import list_devices

pytestmark = pytest.mark.anyio

SECRET = "hub-secret-" + "Kp4" * 10
"""A hub credential value the test hub knows, like its hub secret."""


class ListSink:
    def __init__(self, fail: bool = False) -> None:
        self.records: list[CallRecord] = []
        self.fail = fail

    async def record(self, record: CallRecord) -> None:
        if self.fail:
            raise OSError("disk full")
        self.records.append(record)

    async def close(self) -> None:
        return None


def agent_client(agent) -> AgentClient:
    device = Device(id=agent.device_id, name="n", os="linux", address=agent.host, port=agent.port, credential="c")
    return AgentClient(device, agent.token_file.read_text().strip())


@pytest.fixture
async def hub_context(real_agent, tmp_path):
    offline = Device(id="mac1", name="mac1", os="macos", address="127.0.0.1", port=closed_port(), credential="c")
    registry = Registry([agent_client(real_agent), AgentClient(offline, "x" * 64)], poll_interval_s=30)
    await registry.poll_once()
    env = {"STATE_DIRECTORY": str(tmp_path), "CREDENTIALS_DIRECTORY": str(tmp_path)}
    settings = load_settings(None, env=env, overrides={"wall_time_s": 2, "response_chars": 2000})
    hide = SecretFilter([SECRET, real_agent.token_file.read_text().strip()])
    hub = HubContext(settings=settings, registry=registry, audit=ListSink(), runtime=RuntimeConfig(None), secrets=hide)
    yield hub
    await hub.aclose()


def spec(handler, name: str = "get_file_info", on_device: bool = True) -> ToolSpec:
    ref = reference_tools()[name]
    return ToolSpec(name, ref.description, ref.input_schema, handler, on_device)


def text(result: t.CallToolResult) -> str:
    return "\n".join(b.text for b in result.content if isinstance(b, t.TextContent))


async def test_a_device_tool_gets_the_device_its_client_and_the_arguments_without_device_id(hub_context, workspace):
    seen: list[ToolCall] = []

    async def handler(call: ToolCall) -> str:
        seen.append(call)
        info = await call.client.fs_stat(call.budget, path=call.arguments["path"])
        return f"type={info['type']}"

    result = await run_tool(hub_context, spec(handler), {"path": str(workspace), "deviceId": "test"})
    assert not result.is_error
    assert text(result) == "type=directory"
    call = seen[0]
    assert call.device.id == "test"
    assert call.arguments == {"path": str(workspace)}
    assert call.hub is hub_context
    assert call.budget.wall_time_s == 2


async def test_each_call_is_audited_once_with_what_claude_sent(hub_context, workspace):
    async def handler(call: ToolCall) -> str:
        return "fine"

    await run_tool(hub_context, spec(handler), {"path": str(workspace)})
    [record] = hub_context.audit.records
    assert record.tool == "get_file_info"
    assert record.device_id == "test"
    assert record.arguments == {"path": str(workspace)}
    assert record.result == "fine"
    assert record.ok is True
    assert 0 <= record.duration_ms < 2000
    assert record.timestamp.tzinfo is not None


async def test_tool_errors_become_mcp_errors_with_clear_text(hub_context, workspace):
    async def handler(call: ToolCall) -> str:
        raise ToolInputError("offset must be a whole number")

    result = await run_tool(hub_context, spec(handler), {"path": str(workspace)})
    assert result.is_error
    assert text(result) == "offset must be a whole number"
    [record] = hub_context.audit.records
    assert (record.ok, record.result) == (False, "offset must be a whole number")


async def test_agent_errors_pass_through_as_tool_errors(hub_context):
    async def handler(call: ToolCall) -> str:
        await call.client.fs_stat(call.budget, path="/etc/passwd")
        return "unreachable"

    result = await run_tool(hub_context, spec(handler), {"path": "/etc/passwd"})
    assert result.is_error
    assert text(result).startswith('Device "test": denied by policy')


async def test_unexpected_exceptions_are_reported_without_details_or_traces(hub_context, workspace, caplog):
    async def handler(call: ToolCall) -> str:
        raise KeyError("internal detail")

    caplog.set_level(logging.ERROR)
    result = await run_tool(hub_context, spec(handler), {"path": str(workspace)})
    assert result.is_error
    message = text(result)
    assert "Internal hub error in get_file_info (KeyError)" in message
    assert "internal detail" not in message and "Traceback" not in message
    assert "internal detail" in caplog.text


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({}, "'path' is a required property"),
        ({"path": 3}, "path: 3 is not of type 'string'"),
        ({"path": "/x", "colour": "red"}, "Additional properties are not allowed"),
        ({"path": "/x", "deviceId": 7}, "deviceId: 7 is not of type 'string'"),
    ],
)
async def test_arguments_are_checked_against_the_schema_before_the_tool_runs(hub_context, arguments, message):
    async def handler(call: ToolCall) -> str:
        pytest.fail("the handler must not run")

    result = await run_tool(hub_context, spec(handler), arguments)
    assert result.is_error
    assert text(result).startswith("Invalid arguments for get_file_info: ")
    assert message in text(result)
    [record] = hub_context.audit.records
    assert record.ok is False
    assert record.device_id == (UNKNOWN_DEVICE if "deviceId" in arguments else None)


async def test_an_unknown_or_offline_device_is_an_error_naming_the_devices(hub_context):
    async def handler(call: ToolCall) -> str:
        pytest.fail("the handler must not run")

    result = await run_tool(hub_context, spec(handler), {"path": "/x", "deviceId": "nope"})
    assert result.is_error
    assert text(result).startswith('Unknown deviceId "nope". Devices: test (online), mac1 (offline).')
    assert hub_context.audit.records[0].device_id == UNKNOWN_DEVICE
    result = await run_tool(hub_context, spec(handler), {"path": "/x", "deviceId": "mac1"})
    assert text(result).startswith('Device "mac1" is offline')
    assert hub_context.audit.records[1].device_id == "mac1"


@pytest.mark.parametrize(
    ("device_id", "audited"),
    [("test", "test"), ("mac1", "mac1"), ("phantom", UNKNOWN_DEVICE), ("x" * 5000, UNKNOWN_DEVICE), ("", None)],
)
async def test_a_hub_tool_audits_an_enrolled_device_id_or_a_fixed_marker_never_caller_text(
    hub_context, device_id, audited
):
    async def handler(call: ToolCall) -> str:
        return "set"

    tool = spec(handler, "set_config_value", on_device=False)
    result = await run_tool(hub_context, tool, {"key": "fileReadLineLimit", "value": 10, "deviceId": device_id})
    assert not result.is_error
    [record] = hub_context.audit.records
    assert record.device_id == audited


# --- budgets cover every reply ---------------------------------------------------------------------


async def test_error_replies_are_capped_at_the_response_budget(hub_context, workspace):
    async def handler(call: ToolCall) -> str:
        raise ToolInputError("no such thing: " + "q" * 10_000)

    result = await run_tool(hub_context, spec(handler), {"path": str(workspace)})
    assert result.is_error
    assert sum(len(b.text) for b in result.content) <= 2000
    assert text(result).startswith("no such thing: qqq")
    assert "Truncated by the Ubique hub" in text(result)
    assert hub_context.audit.records[0].result == text(result)


async def test_argument_errors_that_quote_huge_input_are_capped_too(hub_context):
    async def handler(call: ToolCall) -> str:
        pytest.fail("the handler must not run")

    result = await run_tool(hub_context, spec(handler), {"path": ["p" * 50_000]})
    assert result.is_error
    assert text(result).startswith("Invalid arguments for get_file_info: path: ")
    assert sum(len(b.text) for b in result.content) <= 2000


def hanging_client(device_id: str) -> AgentClient:
    """A device whose agent accepts the connection and never answers."""

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return httpx.Response(200, json={})

    device = Device(id=device_id, name=device_id, os="linux", address="127.0.0.1", port=1, credential="c")
    return AgentClient(device, "h" * 64, transport=httpx.MockTransport(handler))


async def test_finding_the_device_counts_against_the_wall_time_budget(hub_context):
    registry = Registry([hanging_client("slow")], poll_interval_s=30, health_timeout_s=10)
    hub = HubContext(hub_context.settings, registry, ListSink(), RuntimeConfig(None))

    async def handler(call: ToolCall) -> str:
        pytest.fail("the handler must not run")

    started = time.monotonic()
    try:
        result = await run_tool(hub, spec(handler), {"path": "/x", "deviceId": "slow"})
    finally:
        await registry.aclose()
    assert time.monotonic() - started < 4
    assert result.is_error
    assert "2 s wall-time budget" in text(result)
    [record] = hub.audit.records
    assert (record.device_id, record.ok) == ("slow", False)


# --- the hub's own credentials never leave it ------------------------------------------------------


async def test_credential_values_are_hidden_in_output_and_the_audited_arguments(hub_context, real_agent, workspace):
    token = real_agent.token_file.read_text().strip()

    async def handler(call: ToolCall) -> str:
        return f"token={token}\nsecret={SECRET}\n"

    result = await run_tool(hub_context, spec(handler), {"path": f"{workspace}/{SECRET}"})
    assert text(result) == f"token={HIDDEN}\nsecret={HIDDEN}\n"
    [record] = hub_context.audit.records
    assert record.arguments == {"path": f"{workspace}/{HIDDEN}"}
    assert record.result == text(result)


async def test_credential_values_are_hidden_in_errors_and_in_the_log_of_a_hub_bug(hub_context, workspace, caplog):
    async def failing(call: ToolCall) -> str:
        raise ToolInputError(f"bad value {SECRET}")

    async def buggy(call: ToolCall) -> str:
        raise KeyError(f"lookup of {SECRET}")

    caplog.set_level(logging.DEBUG)
    first = await run_tool(hub_context, spec(failing), {"path": str(workspace)})
    second = await run_tool(hub_context, spec(buggy), {"path": str(workspace)})
    assert text(first) == f"bad value {HIDDEN}"
    assert "Internal hub error in get_file_info (KeyError)" in text(second)
    assert f"lookup of {HIDDEN}" in caplog.text
    everything = caplog.text + repr(hub_context.audit.records) + text(first) + text(second)
    assert SECRET not in everything


def leaking_client(device_id: str, token: str) -> AgentClient:
    """A device whose every request fails with a transport error that quotes the bearer token, as h11
    does for a header value it refuses."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.LocalProtocolError(f"Illegal header value b'Bearer {token}'", request=request)

    device = Device(id=device_id, name=device_id, os="linux", address="127.0.0.1", port=1, credential="c")
    return AgentClient(device, token, transport=httpx.MockTransport(handler))


async def test_a_transport_error_quoting_the_token_surfaces_nowhere(hub_context, caplog):
    token = "leaky-" + "Tk9" * 12
    registry = Registry([leaking_client("leaky", token)], poll_interval_s=30)
    hub = HubContext(hub_context.settings, registry, ListSink(), RuntimeConfig(None))
    caplog.set_level(logging.DEBUG)

    async def handler(call: ToolCall) -> str:
        pytest.fail("the device is offline")

    try:
        listed = await run_tool(hub, spec(list_devices, "list_devices", on_device=False), {})
        called = await run_tool(hub, spec(handler), {"path": "/x", "deviceId": "leaky"})
    finally:
        await registry.aclose()
    assert "could not send a valid HTTP request" in text(listed)
    assert called.is_error and "could not send a valid HTTP request" in text(called)
    seen = [text(listed), text(called), registry.status("leaky").error, caplog.text, repr(hub.audit.records)]
    assert not any(token in piece or "Illegal header" in piece for piece in seen)


async def test_a_call_that_finds_the_device_gone_marks_it_offline(hub_context, start_agent, tmp_path):
    gone = start_agent("gone")
    registry = Registry([agent_client(gone)], poll_interval_s=30)
    await registry.poll_once()
    hub = HubContext(hub_context.settings, registry, ListSink(), RuntimeConfig(None))
    gone.stop()

    async def handler(call: ToolCall) -> str:
        await call.client.fs_stat(call.budget, path=call.arguments["path"])
        return "unreachable"

    try:
        result = await run_tool(hub, spec(handler), {"path": str(gone.workspace)})
        assert result.is_error and "cannot reach" in text(result)
        assert registry.status("gone").state is DeviceState.OFFLINE
        assert "cannot reach" in registry.status("gone").error
    finally:
        await registry.aclose()


async def test_a_tool_that_runs_past_the_wall_time_is_stopped(hub_context, workspace):
    async def handler(call: ToolCall) -> str:
        await asyncio.sleep(10)
        return "too late"

    result = await run_tool(hub_context, spec(handler), {"path": str(workspace)})
    assert result.is_error
    assert "2 s wall-time budget" in text(result)
    assert 1900 <= hub_context.audit.records[0].duration_ms < 3000


async def test_responses_are_capped_at_the_response_budget(hub_context, workspace):
    async def handler(call: ToolCall) -> str:
        return "z" * 10_000

    result = await run_tool(hub_context, spec(handler), {"path": str(workspace)})
    assert not result.is_error
    assert sum(len(b.text) for b in result.content) <= 2000
    assert "Truncated by the Ubique hub" in text(result)


async def test_content_blocks_pass_through(hub_context, workspace):
    blocks = [t.TextContent(type="text", text="a"), t.ImageContent(type="image", data="QUJD", mime_type="image/png")]

    async def handler(call: ToolCall):
        return blocks

    result = await run_tool(hub_context, spec(handler), {"path": str(workspace)})
    assert result.content == blocks
    assert hub_context.audit.records[0].result == "a\n[image/png image, 4 base64 characters]"


async def test_a_hub_tool_keeps_device_id_and_has_no_device(hub_context):
    seen: list[ToolCall] = []

    async def handler(call: ToolCall) -> str:
        seen.append(call)
        return "ok"

    result = await run_tool(hub_context, spec(handler, "get_usage_stats", on_device=False), {"deviceId": "mac1"})
    assert not result.is_error
    assert seen[0].device is None
    assert seen[0].arguments == {"deviceId": "mac1"}
    with pytest.raises(RuntimeError, match="hub tool"):
        seen[0].client
    assert hub_context.audit.records[0].device_id == "mac1"


async def test_a_hub_tool_that_routes_to_a_device_is_audited_with_that_device(hub_context):
    async def handler(call: ToolCall) -> str:
        call.route_to(await call.hub.registry.acquire(None))
        return "routed"

    result = await run_tool(hub_context, spec(handler, "read_process_output", on_device=False), {"pid": 5})
    assert not result.is_error
    [record] = hub_context.audit.records
    assert record.device_id == "test"
    assert record.arguments == {"pid": 5}


async def test_a_routed_call_that_fails_is_audited_with_the_routed_device(hub_context):
    async def handler(call: ToolCall) -> str:
        call.route_to(await call.hub.registry.acquire("test"))
        raise ToolInputError("no such session")

    result = await run_tool(hub_context, spec(handler, "read_process_output", on_device=False), {"pid": 5})
    assert result.is_error
    [record] = hub_context.audit.records
    assert (record.device_id, record.ok) == ("test", False)


async def test_route_to_is_set_once_and_only_for_hub_tools(hub_context, workspace):
    seen: list[ToolCall] = []

    async def handler(call: ToolCall) -> str:
        seen.append(call)
        return "ok"

    await run_tool(hub_context, spec(handler, "read_process_output", on_device=False), {"pid": 5})
    await run_tool(hub_context, spec(handler), {"path": str(workspace)})
    hub_call, device_call = seen
    device = hub_context.registry.status("test").device
    hub_call.route_to(device)
    assert hub_call.routed_device == device
    with pytest.raises(RuntimeError, match="already routed"):
        hub_call.route_to(device)
    with pytest.raises(RuntimeError, match="device tool"):
        device_call.route_to(device)


async def test_an_audit_failure_does_not_fail_the_call(hub_context, workspace, caplog):
    async def handler(call: ToolCall) -> str:
        return "fine"

    broken = HubContext(hub_context.settings, hub_context.registry, ListSink(fail=True), hub_context.runtime)
    caplog.set_level(logging.ERROR)
    result = await run_tool(broken, spec(handler), {"path": str(workspace)})
    assert text(result) == "fine"
    assert "audit" in caplog.text


async def test_budgets_default_from_settings(hub_context):
    assert hub_context.settings.budgets == Budgets(wall_time_s=2.0, response_chars=2000)
