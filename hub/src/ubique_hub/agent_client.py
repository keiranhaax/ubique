"""HTTP client for one device's ubique-agent (JSON over Tailscale, bearer token).

Every request carries `X-Ubique-Timeout-Ms` derived from the call's remaining budget, so the agent
stops waiting shortly before the hub has to answer Claude. Replies are JSON objects; an error reply
raises the AgentError subclass for its code (see errors.AGENT_ERRORS), connection failures raise
DeviceOffline, and replies that make no sense raise AgentProtocolError.

The bearer token is read once from its credential file and checked there (ubique_hub.credentials). It
never appears in a repr, a log line or an exception message. A request that gets no HTTP reply is
described by a fixed reason (connection refused, host unreachable, protocol error, ...) chosen from the
exception's type and errno, never by the library's own message, which can quote a request header; the
transport exception is not chained either.

There is one thin method per agent endpoint. Each takes the call's Budget and the agent's JSON body
as keyword arguments, exactly as the agent's handlers expect them (agent/internal/server/handlers.go):

    entries = await client.fs_list(call.budget, path="/tmp", depth=2)

Bodies never stay behind in httpx's objects. httpx keeps every Request and Response in a reference cycle,
so a body either one held would stay in memory until the garbage collector's next full pass: a whole
document (as base64) for read_bytes and write, outside the room the hub keeps for documents
(documents/room.py). So a request body is streamed from a OneShot, which lets go of it once sent, and a
reply is read into a buffer of the hub's own.
"""

import errno
import json
from collections.abc import Generator, Mapping
from pathlib import Path
from typing import Any

import httpx

from ubique_hub.budget import Budget
from ubique_hub.credentials import read_credential
from ubique_hub.devices import Device
from ubique_hub.errors import AGENT_ERRORS, AgentError, AgentProtocolError, AgentTimeout, DeviceOffline

TIMEOUT_HEADER = "X-Ubique-Timeout-Ms"
MIN_CALL_S = 0.05
"""A call with less time left than this fails with BudgetExceeded before it is sent."""

JSONObject = dict[str, Any]

ERRNO_REASONS = {
    errno.ECONNREFUSED: "connection refused",
    errno.EHOSTUNREACH: "host unreachable",
    errno.ENETUNREACH: "network unreachable",
    errno.EHOSTDOWN: "host is down",
    errno.ENETDOWN: "network is down",
    errno.ECONNRESET: "connection reset",
    errno.ECONNABORTED: "connection aborted",
    errno.EPIPE: "connection closed",
    errno.ETIMEDOUT: "connection timed out",
    errno.EADDRNOTAVAIL: "address not available",
}
"""Why a connection failed, by the errno of the OSError underneath the transport exception."""

TYPE_REASONS: tuple[tuple[type[httpx.TransportError], str], ...] = (
    (httpx.RemoteProtocolError, "the connection closed without a valid HTTP reply"),
    (httpx.LocalProtocolError, "the hub could not send a valid HTTP request"),
    (httpx.ReadError, "the connection broke while reading the reply"),
    (httpx.WriteError, "the connection broke while sending the request"),
    (httpx.ConnectError, "connection failed"),
)
"""Why a request failed, by transport exception type, when no errno says more."""

_CAUSE_DEPTH = 8


class _BearerAuth(httpx.Auth):
    def __init__(self, token: str) -> None:
        self._header = f"Bearer {token}"

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        request.headers["Authorization"] = self._header
        yield request

    def __repr__(self) -> str:
        return "_BearerAuth(<hidden>)"


class OneShot:
    """A request body for httpx that hands over its bytes once and keeps no reference to them."""

    def __init__(self, data: bytes) -> None:
        self._data: bytes | None = data

    def __aiter__(self) -> "OneShot":
        return self

    async def __anext__(self) -> bytes:
        data, self._data = self._data, None
        if data is None:
            raise StopAsyncIteration
        return data

    def drop(self) -> None:
        self._data = None


def json_body(body: JSONObject | None) -> tuple[dict[str, str], OneShot | None]:
    """A request's extra headers and its body, encoded as httpx's json= would; nothing for no body."""
    if body is None:
        return {}, None
    data = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return {"Content-Type": "application/json", "Content-Length": str(len(data))}, OneShot(data)


class AgentClient:
    def __init__(self, device: Device, token: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.device = device
        self._http = httpx.AsyncClient(
            base_url=device.base_url, auth=_BearerAuth(token), transport=transport, trust_env=False
        )

    @classmethod
    def from_credential(cls, device: Device, path: Path) -> "AgentClient":
        """A client with the token in path, checked by read_credential (raises CredentialError)."""
        return cls(device, read_credential(path, token_label(device)))

    def __repr__(self) -> str:
        return f"AgentClient({self.device.id!r}, {self.device.base_url!r})"

    async def aclose(self) -> None:
        await self._http.aclose()

    async def post(self, path: str, body: Mapping[str, Any] | None = None, *, budget: Budget) -> JSONObject:
        """POST body as JSON to an agent path and return the reply object; the agent waits at most
        until shortly before the budget ends."""
        budget.ensure(MIN_CALL_S)
        remaining = budget.remaining_s()
        return await self._request("POST", path, dict(body or {}), remaining)

    async def get(self, path: str, *, budget: Budget) -> JSONObject:
        budget.ensure(MIN_CALL_S)
        return await self._request("GET", path, None, budget.remaining_s())

    async def health(self, *, timeout_s: float) -> JSONObject:
        """GET /v1/health with its own short timeout (used by the registry's polling)."""
        return await self._request("GET", "/v1/health", None, timeout_s)

    async def _request(self, method: str, path: str, body: JSONObject | None, timeout_s: float) -> JSONObject:
        grace = min(0.5, timeout_s / 4)
        headers, content = json_body(body)
        headers[TIMEOUT_HEADER] = str(max(1, int((timeout_s - grace) * 1000)))
        try:
            status, reply = await self._exchange(method, path, content, headers, timeout_s)
        except httpx.TransportError as e:
            raise transport_error(self.device, e, timeout_s) from None
        finally:
            if content is not None:
                content.drop()  # not sent: the request failed before its body went out
        return parse_reply(self.device.id, status, reply)

    async def _exchange(
        self, method: str, path: str, content: OneShot | None, headers: dict[str, str], timeout_s: float
    ) -> tuple[int, bytearray]:
        """One HTTP exchange: the reply's status and its body, read into a buffer of the hub's own."""
        async with self._http.stream(method, path, content=content, headers=headers, timeout=timeout_s) as response:
            reply = bytearray()
            async for chunk in response.aiter_bytes():
                reply += chunk
            return response.status_code, reply

    # --- one method per agent endpoint (bodies as in agent/internal/server/handlers.go) ---------

    async def policy(self, budget: Budget) -> JSONObject:
        return await self.get("/v1/policy", budget=budget)

    async def shutdown(self, budget: Budget) -> JSONObject:
        return await self.post("/v1/shutdown", {}, budget=budget)

    async def fs_stat(self, budget: Budget, **body: Any) -> JSONObject:
        return await self.post("/v1/fs/stat", body, budget=budget)

    async def fs_list(self, budget: Budget, **body: Any) -> JSONObject:
        return await self.post("/v1/fs/list", body, budget=budget)

    async def fs_mkdir(self, budget: Budget, **body: Any) -> JSONObject:
        return await self.post("/v1/fs/mkdir", body, budget=budget)

    async def fs_move(self, budget: Budget, **body: Any) -> JSONObject:
        return await self.post("/v1/fs/move", body, budget=budget)

    async def fs_read_text(self, budget: Budget, **body: Any) -> JSONObject:
        return await self.post("/v1/fs/read_text", body, budget=budget)

    async def fs_read_bytes(self, budget: Budget, **body: Any) -> JSONObject:
        return await self.post("/v1/fs/read_bytes", body, budget=budget)

    async def fs_write(self, budget: Budget, **body: Any) -> JSONObject:
        return await self.post("/v1/fs/write", body, budget=budget)

    async def fs_edit_text(self, budget: Budget, **body: Any) -> JSONObject:
        return await self.post("/v1/fs/edit_text", body, budget=budget)

    async def search_start(self, budget: Budget, **body: Any) -> JSONObject:
        return await self.post("/v1/search/start", body, budget=budget)

    async def search_results(self, budget: Budget, **body: Any) -> JSONObject:
        return await self.post("/v1/search/results", body, budget=budget)

    async def search_stop(self, budget: Budget, **body: Any) -> JSONObject:
        return await self.post("/v1/search/stop", body, budget=budget)

    async def search_list(self, budget: Budget) -> JSONObject:
        return await self.post("/v1/search/list", {}, budget=budget)

    async def proc_start(self, budget: Budget, **body: Any) -> JSONObject:
        return await self.post("/v1/proc/start", body, budget=budget)

    async def proc_input(self, budget: Budget, **body: Any) -> JSONObject:
        return await self.post("/v1/proc/input", body, budget=budget)

    async def proc_output(self, budget: Budget, **body: Any) -> JSONObject:
        return await self.post("/v1/proc/output", body, budget=budget)

    async def proc_terminate(self, budget: Budget, **body: Any) -> JSONObject:
        return await self.post("/v1/proc/terminate", body, budget=budget)

    async def proc_sessions(self, budget: Budget) -> JSONObject:
        return await self.post("/v1/proc/sessions", {}, budget=budget)

    async def ps_list(self, budget: Budget) -> JSONObject:
        return await self.post("/v1/ps/list", {}, budget=budget)

    async def ps_kill(self, budget: Budget, **body: Any) -> JSONObject:
        return await self.post("/v1/ps/kill", body, budget=budget)

    async def fetch(self, budget: Budget, **body: Any) -> JSONObject:
        return await self.post("/v1/fetch", body, budget=budget)


def token_label(device: Device) -> str:
    return f"device {device.id} token"


def transport_error(device: Device, error: httpx.TransportError, timeout_s: float) -> AgentError:
    """The hub exception for a request that got no HTTP reply. Its message is built from fixed text
    only (see transport_reason)."""
    where = f"{device.address}:{device.port}"
    if isinstance(error, httpx.ConnectTimeout):
        return DeviceOffline(device.id, f"no answer from {where} within {timeout_s:g} s")
    if isinstance(error, httpx.TimeoutException):
        return AgentTimeout(device.id, f"no reply within {timeout_s:g} s")
    return DeviceOffline(device.id, f"cannot reach {where} ({transport_reason(error)})")


def transport_reason(error: httpx.TransportError) -> str:
    """A fixed description of why a request failed: from the errno underneath it, else from its type."""
    code = os_errno(error)
    if code in ERRNO_REASONS:
        return ERRNO_REASONS[code]
    for kind, reason in TYPE_REASONS:
        if isinstance(error, kind):
            return reason
    return f"transport error ({type(error).__name__})"


def os_errno(error: BaseException) -> int | None:
    """The errno of the first OSError in the exception's cause chain (httpx wraps httpcore, which
    wraps the socket's OSError), or None."""
    current: BaseException | None = error
    for _ in range(_CAUSE_DEPTH):
        if current is None:
            return None
        if isinstance(current, OSError) and current.errno:
            return current.errno
        current = current.__cause__ or current.__context__
    return None


def parse_reply(device_id: str, status: int, content: bytes | bytearray) -> JSONObject:
    """The agent's JSON object for a 200 reply; otherwise raise the error the reply describes."""
    body = _json_object(content)
    if status == 200 and body is not None:
        return body
    error = body.get("error") if body is not None else None
    if not isinstance(error, dict):
        raise AgentProtocolError(device_id, f"unexpected HTTP {status} reply", status=status)
    code = str(error.get("code", ""))
    message = str(error.get("message") or code)
    kind = AGENT_ERRORS.get(code)
    if kind is None:
        raise AgentError(device_id, f"{message} (agent error code {code!r})", status=status, result=body.get("result"))
    raise kind(device_id, message, status=status, result=body.get("result"))


def _json_object(content: bytes | bytearray) -> JSONObject | None:
    try:
        value = json.loads(content)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None
