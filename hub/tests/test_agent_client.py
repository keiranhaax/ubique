"""The hub's HTTP client for one device agent, against a real temporary agent."""

import errno
import gc
import json
import logging
import os
import re
from pathlib import Path

import httpx
import pytest

from conftest import AGENT_DIR, closed_port
from ubique_hub import errors
from ubique_hub.agent_client import TIMEOUT_HEADER, AgentClient
from ubique_hub.budget import Budget
from ubique_hub.config import Budgets
from ubique_hub.credentials import CredentialError
from ubique_hub.devices import Device

pytestmark = pytest.mark.anyio


def device_for(agent, **fields) -> Device:
    base = dict(id=agent.device_id, name="t", os="linux", address=agent.host, port=agent.port, credential="t.token")
    return Device(**(base | fields))


def token_of(agent) -> str:
    return agent.token_file.read_text().strip()


@pytest.fixture
async def client(real_agent):
    c = AgentClient(device_for(real_agent), token_of(real_agent))
    yield c
    await c.aclose()


def budget(seconds: float = 30.0) -> Budget:
    return Budget.start(Budgets(wall_time_s=seconds, response_chars=100_000))


async def test_health_reports_the_agent(client, real_agent):
    health = await client.health(timeout_s=5)
    assert health["deviceId"] == real_agent.device_id
    assert health["os"] == "linux"
    assert health["version"]
    assert health["bootId"]


async def test_every_endpoint_method_reaches_its_route(client, workspace):
    b = budget()
    d = str(workspace / "d")
    assert (await client.fs_mkdir(b, path=d))["created"] is True
    f = d + "/a.txt"
    await client.fs_write(b, path=f, content="one\ntwo\n", mode="rewrite")
    assert (await client.fs_read_text(b, path=f, offset=0, length=10))["content"].startswith("one\ntwo")
    assert (await client.fs_read_bytes(b, path=f, offset=0, length=3))["data"] == "b25l"
    assert (await client.fs_stat(b, path=f))["size"] == 8
    assert any(e["path"] == "a.txt" for e in (await client.fs_list(b, path=d, depth=1))["entries"])
    await client.fs_edit_text(b, path=f, old="two", new="three", expected=1)
    await client.fs_move(b, source=f, destination=d + "/b.txt")
    started = await client.search_start(b, path=d, pattern="three", searchType="content", wait_ms=2000)
    sid = started["sessionId"]
    assert (await client.search_results(b, sessionId=sid, offset=0, length=10))["sessionId"] == sid
    assert any(s["sessionId"] == sid for s in (await client.search_list(b))["sessions"])
    await client.search_stop(b, sessionId=sid)
    repl = await client.proc_start(b, command="cat", wait_ms=200)
    boot = repl["bootId"]
    await client.proc_input(b, pid=repl["pid"], bootId=boot, input="hello\n", wait_ms=500, wait_for_prompt=False)
    assert "hello" in (await client.proc_output(b, pid=repl["pid"], bootId=boot, offset=-5, wait_ms=0))["output"]
    assert any(s["pid"] == repl["pid"] for s in (await client.proc_sessions(b))["sessions"])
    await client.proc_terminate(b, pid=repl["pid"], bootId=boot)
    sleeper = await client.proc_start(b, command="sleep 30", wait_ms=100)
    assert any(p["pid"] == sleeper["pid"] for p in (await client.ps_list(b))["processes"])
    assert (await client.ps_kill(b, pid=sleeper["pid"]))["killed"] == [sleeper["pid"]]
    assert "allowedDirectories" in (await client.policy(b))["policy"]
    with pytest.raises(errors.AgentError) as info:
        await client.fetch(b, url=f"http://127.0.0.1:{closed_port()}/", timeout_ms=2000)
    assert not isinstance(info.value, errors.AgentProtocolError)


async def test_a_document_body_goes_with_its_call_not_to_the_garbage_collector(client, workspace):
    """httpx keeps every Request and Response in a reference cycle, so a body either one held would stay
    in the hub's memory until the collector's next full pass: a whole document for read_bytes and write,
    outside the room the hub keeps for documents (documents/room.py)."""
    data = os.urandom(1 << 20)
    (workspace / "big.bin").write_bytes(data)
    gc.collect()
    gc.disable()
    try:
        reply = await client.fs_read_bytes(budget(), path=str(workspace / "big.bin"), offset=0, length=len(data) + 1)
        await client.fs_write(budget(), path=str(workspace / "copy.bin"), data=reply["data"], mode="rewrite")
        del reply
        gc.set_debug(gc.DEBUG_SAVEALL)
        gc.collect()
        held = [r for o in gc.garbage for r in gc.get_referents(o)]  # bytes and str are not tracked themselves
        left = [type(r).__name__ for r in held if isinstance(r, (bytes, bytearray, str)) and len(r) >= len(data)]
    finally:
        gc.set_debug(0)
        gc.garbage.clear()
        gc.enable()
    assert (workspace / "copy.bin").read_bytes() == data
    assert left == []


async def test_shutdown_disables_the_device(start_agent):
    agent = start_agent("shutdown")
    c = AgentClient(device_for(agent), token_of(agent))
    try:
        assert (await c.shutdown(budget()))["disabled"] is True
        with pytest.raises(errors.DeviceDisabled, match="ubique-agent enable"):
            await c.fs_stat(budget(), path=str(agent.workspace))
        assert (await c.health(timeout_s=5))["disabled"] is True
    finally:
        await c.aclose()


async def test_policy_refusals_become_typed_errors_with_the_device_and_a_hint(client):
    with pytest.raises(errors.PolicyDenied) as info:
        await client.fs_stat(budget(), path="/etc/passwd")
    e = info.value
    assert (e.code, e.status, e.device_id) == ("denied", 403, "test")
    assert str(e).startswith('Device "test": denied by policy')
    assert "policy file" in str(e)


async def test_missing_files_are_not_found(client, workspace):
    with pytest.raises(errors.NotFound):
        await client.fs_stat(budget(), path=str(workspace / "absent"))


async def test_a_near_miss_keeps_the_agent_partial_result(client, workspace):
    f = str(workspace / "near.txt")
    await client.fs_write(budget(), path=f, content="hello world\n", mode="rewrite")
    with pytest.raises(errors.NoMatch) as info:
        await client.fs_edit_text(budget(), path=f, old="hello  world", new="bye", expected=1)
    assert info.value.status == 422
    assert info.value.result["nearMiss"]


async def test_a_stale_boot_id_is_agent_restarted(client):
    with pytest.raises(errors.AgentRestarted, match="start a new one"):
        await client.proc_output(budget(), pid=1, bootId="not-this-boot")


async def test_a_wrong_token_is_an_auth_error(real_agent):
    c = AgentClient(device_for(real_agent), "f" * 64)
    try:
        with pytest.raises(errors.AgentAuthError, match="token"):
            await c.health(timeout_s=5)
    finally:
        await c.aclose()


async def test_an_unreachable_device_is_offline(real_agent):
    c = AgentClient(device_for(real_agent, port=closed_port()), "f" * 64)
    try:
        with pytest.raises(errors.DeviceOffline, match="cannot reach 127.0.0.1"):
            await c.fs_stat(budget(), path="/")
    finally:
        await c.aclose()


async def test_the_token_never_shows_in_repr_errors_or_logs(real_agent, caplog):
    token = "s3cr3t" * 11
    c = AgentClient(device_for(real_agent, port=closed_port()), token)
    caplog.set_level(logging.DEBUG)
    try:
        with pytest.raises(errors.DeviceOffline) as info:
            await c.fs_stat(budget(), path="/")
        assert token not in repr(c)
        assert token not in str(info.value)
        assert info.value.__cause__ is None
        assert token not in caplog.text
    finally:
        await c.aclose()


def test_every_agent_error_code_has_a_typed_exception():
    source = "".join(p.read_text() for p in (AGENT_DIR / "internal" / "server").glob("*.go"))
    codes = set(re.findall(r'http\.Status\w+,\s*"([a-z_]+)"', source))
    assert len(codes) >= 18
    assert codes <= set(errors.AGENT_ERRORS)
    for code in codes:
        assert errors.AGENT_ERRORS[code].code == code


def mock_client(handler) -> AgentClient:
    device = Device(id="m", name="m", os="linux", address="127.0.0.1", port=1, credential="m.token")
    return AgentClient(device, "t" * 64, transport=httpx.MockTransport(handler))


async def test_requests_carry_the_token_and_a_deadline_inside_the_budget():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    c = mock_client(handler)
    assert await c.post("/v1/fs/stat", {"path": "/x"}, budget=budget(10)) == {"ok": True}
    request = seen[0]
    assert request.headers["Authorization"] == "Bearer " + "t" * 64
    assert 9000 <= int(request.headers[TIMEOUT_HEADER]) < 10_000
    assert json.loads(request.content) == {"path": "/x"}
    assert request.headers["Content-Type"] == "application/json"
    assert request.headers["Content-Length"] == str(len(request.content))
    assert "Transfer-Encoding" not in request.headers  # the agent gets a plain body, not chunks
    await c.aclose()


async def test_a_spent_budget_stops_the_call_before_it_is_sent():
    c = mock_client(lambda r: pytest.fail("the request should not be sent"))
    with pytest.raises(errors.BudgetExceeded):
        await c.post("/v1/fs/stat", {}, budget=budget(0.01))
    await c.aclose()


@pytest.mark.parametrize(
    ("response", "kind", "message"),
    [
        (httpx.Response(404, text="404 page not found"), errors.AgentProtocolError, "unexpected HTTP 404"),
        (httpx.Response(200, json=[1, 2]), errors.AgentProtocolError, "unexpected HTTP 200"),
        (httpx.Response(418, json={"error": {"code": "teapot", "message": "short and stout"}}), errors.AgentError,
         "short and stout"),
    ],
)
async def test_replies_the_hub_does_not_expect_are_reported(response, kind, message):
    c = mock_client(lambda r: response)
    with pytest.raises(kind, match=message) as info:
        await c.post("/v1/fs/stat", {}, budget=budget())
    assert type(info.value) is kind
    await c.aclose()


async def test_a_slow_agent_is_a_timeout():
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    c = mock_client(handler)
    with pytest.raises(errors.AgentTimeout, match="no reply within"):
        await c.post("/v1/fs/stat", {}, budget=budget())
    await c.aclose()


LEAKED = "Bearer " + "t" * 64
"""What a library message could quote: the Authorization header value."""


def failing_with(kind: type[httpx.TransportError], os_errno: int | None = None):
    """A transport handler that raises `kind` with the token in its text, caused (like httpx's own
    errors) by an OSError that also quotes it."""

    def handler(request: httpx.Request) -> httpx.Response:
        try:
            raise OSError(os_errno, f"socket error for {LEAKED}")
        except OSError as cause:
            raise kind(f"Illegal header value b'{LEAKED}'", request=request) from cause

    return handler


@pytest.mark.parametrize(
    ("kind", "os_errno", "error", "reason"),
    [
        (httpx.ConnectError, errno.ECONNREFUSED, errors.DeviceOffline, "cannot reach 127.0.0.1:1 (connection refused)"),
        (httpx.ConnectError, errno.EHOSTUNREACH, errors.DeviceOffline, "cannot reach 127.0.0.1:1 (host unreachable)"),
        (httpx.ConnectError, errno.ENETUNREACH, errors.DeviceOffline, "cannot reach 127.0.0.1:1 (network unreachable)"),
        (httpx.ConnectError, None, errors.DeviceOffline, "cannot reach 127.0.0.1:1 (connection failed)"),
        (httpx.ReadError, errno.ECONNRESET, errors.DeviceOffline, "cannot reach 127.0.0.1:1 (connection reset)"),
        (httpx.ReadError, None, errors.DeviceOffline, "the connection broke while reading the reply"),
        (httpx.WriteError, None, errors.DeviceOffline, "the connection broke while sending the request"),
        (httpx.RemoteProtocolError, None, errors.DeviceOffline, "the connection closed without a valid HTTP reply"),
        (httpx.LocalProtocolError, None, errors.DeviceOffline, "the hub could not send a valid HTTP request"),
        (httpx.UnsupportedProtocol, None, errors.DeviceOffline, "transport error (UnsupportedProtocol)"),
        (httpx.ConnectTimeout, None, errors.DeviceOffline, "no answer from 127.0.0.1:1 within "),
        (httpx.PoolTimeout, None, errors.AgentTimeout, "no reply within "),
    ],
)
async def test_transport_failures_get_fixed_messages_that_never_quote_the_library(kind, os_errno, error, reason, caplog):
    caplog.set_level(logging.DEBUG)
    c = mock_client(failing_with(kind, os_errno))
    try:
        with pytest.raises(error) as info:
            await c.post("/v1/fs/stat", {}, budget=budget(30))
    finally:
        await c.aclose()
    assert reason in str(info.value)
    assert type(info.value) is error
    for text in (str(info.value), info.value.agent_message, caplog.text):
        assert "t" * 64 not in text and "Illegal header" not in text and "socket error" not in text
    assert info.value.__cause__ is None and info.value.__suppress_context__


def test_from_credential_reads_and_checks_the_token_file(tmp_path):
    device = Device(id="m", name="m", os="linux", address="127.0.0.1", port=1, credential="m.token")
    for name, text in [("m.token", "abc" * 20 + "\n"), ("empty.token", "\n"), ("bell.token", "abc\x07" * 20)]:
        (tmp_path / name).write_text(text)
        (tmp_path / name).chmod(0o600)
    assert AgentClient.from_credential(device, tmp_path / "m.token").device == device
    with pytest.raises(CredentialError, match="device m token .*empty"):
        AgentClient.from_credential(device, tmp_path / "empty.token")
    with pytest.raises(CredentialError, match="cannot go in an HTTP header"):
        AgentClient.from_credential(device, tmp_path / "bell.token")
    with pytest.raises(CredentialError, match="cannot read"):
        AgentClient.from_credential(device, Path(tmp_path / "absent.token"))
