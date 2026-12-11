"""The hub's ASGI app: MCP Streamable HTTP at settings.mcp_path, behind the secret header.

Stateless Streamable HTTP with JSON responses: no MCP session lives on the hub, so a hub restart does
not strand clients (a process session lives on its device and is addressed by deviceId and PID).

Every HTTP request must carry settings.secret_header with the hub secret (ubique-gateway sets it and
overwrites any value the client sent). The comparison is constant-time; the secret is never logged.
The hub secret and every device token are checked when they are loaded (ubique_hub.credentials), and
their values go into HubContext.secrets so the pipeline can keep them out of replies, logs and the audit.
"""

import asyncio
import contextlib
import hmac
from collections.abc import AsyncIterator, Iterable, Mapping
from pathlib import Path

import mcp_types as t
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from ubique_hub import __version__
from ubique_hub.agent_client import AgentClient, token_label
from ubique_hub.audit import create_sink
from ubique_hub.config import Settings
from ubique_hub.context import HubContext
from ubique_hub.credentials import SecretFilter, read_credential
from ubique_hub.devices import load_devices
from ubique_hub.pipeline import run_tool, unknown_tool
from ubique_hub.registry import Registry
from ubique_hub.runtime_config import FILE_NAME, RuntimeConfig
from ubique_hub.tools import ToolSpec, registered_tools
from ubique_hub.documents import pdf_write  # noqa: F401  (registers write_pdf)
from ubique_hub.tools import admin, devices, files, processes, search  # noqa: F401  (registers their tools)

MAX_REQUEST_BYTES = 10 * 1024 * 1024
"""Matches the gateway's MCP request size limit, so chunked writes fit."""


def instructions(settings: Settings) -> str:
    budgets = settings.budgets
    return (
        "Ubique runs Desktop Commander-style tools (files, search, terminals, processes) on the user's "
        "machines. Call list_devices to see which devices are online and their IDs. Pass deviceId to "
        "choose a device; it may be omitted only when exactly one device is online. The exception: a call "
        "that names a process by pid or a search by sessionId that the hub started goes to the device "
        "that runs it without deviceId, even when several devices are online. Paths and commands refer to "
        f"the selected device. Each call is bounded ({budgets.wall_time_s:g} s, "
        f"{budgets.response_chars:,} characters): run long work with start_process and read it later "
        "with read_process_output."
    )


def read_secret(path: Path) -> bytes:
    """The hub secret, checked like every credential (raises CredentialError)."""
    return read_credential(path, "the hub secret").encode()


def build_hub(settings: Settings, hidden: Iterable[str] = ()) -> HubContext:
    """Load devices and their tokens and set up the registry, audit sink and runtime config. The tokens,
    and the values in `hidden` (the hub secret), go into the context's SecretFilter."""
    enrolled = load_devices(settings.devices_file, settings.credentials_dir)
    tokens = [read_credential(settings.credential_path(d.credential), token_label(d)) for d in enrolled]
    clients = [AgentClient(device, token) for device, token in zip(enrolled, tokens, strict=True)]
    settings.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return HubContext(
        settings=settings,
        registry=Registry(clients, poll_interval_s=settings.poll_interval_s),
        audit=create_sink(settings),
        runtime=RuntimeConfig(settings.state_dir / FILE_NAME),
        secrets=SecretFilter([*hidden, *tokens]),
    )


class SecretHeaderMiddleware:
    """Refuses every HTTP request that does not carry exactly one header `name` equal to `secret`."""

    def __init__(self, app: ASGIApp, name: str, secret: bytes) -> None:
        self.app = app
        self.name = name.lower().encode()
        self.secret = secret

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not self.authorized(scope["headers"]):
            await JSONResponse({"error": "forbidden"}, status_code=403)(scope, receive, send)
            return
        await self.app(scope, receive, send)

    def authorized(self, headers: list[tuple[bytes, bytes]]) -> bool:
        values = [value for key, value in headers if key == self.name]
        return len(values) == 1 and hmac.compare_digest(values[0], self.secret)


def create_mcp_server(hub: HubContext, tools: Mapping[str, ToolSpec]) -> Server:
    async def list_tools(ctx: object, params: object) -> t.ListToolsResult:
        return t.ListToolsResult(tools=[spec.to_mcp() for spec in tools.values()])

    async def call_tool(ctx: object, params: t.CallToolRequestParams) -> t.CallToolResult:
        spec = tools.get(params.name)
        if spec is None:
            return unknown_tool(hub, params.name, list(tools))
        return await run_tool(hub, spec, params.arguments)

    return Server(
        "ubique-hub",
        version=__version__,
        instructions=instructions(hub.settings),
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


def create_app(settings: Settings, *, tools: Mapping[str, ToolSpec] | None = None) -> Starlette:
    """The hub app. Raises ConfigError, DeviceFileError or CredentialError when it cannot start.
    `tools` replaces the registered tools (tests); app.state.hub is the HubContext."""
    secret = read_secret(settings.credential_path(settings.secret_credential))
    hub = build_hub(settings, hidden=[secret.decode()])
    manager = StreamableHTTPSessionManager(
        app=create_mcp_server(hub, registered_tools() if tools is None else tools),
        stateless=True,
        json_response=True,
        max_request_body_size=MAX_REQUEST_BYTES,
    )

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async with manager.run():
            await hub.registry.poll_once()
            poller = asyncio.create_task(hub.registry.run())
            try:
                yield
            finally:
                poller.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await poller
                await hub.aclose()

    app = Starlette(routes=[Route(settings.mcp_path, endpoint=StreamableHTTPASGIApp(manager))], lifespan=lifespan)
    app.add_middleware(SecretHeaderMiddleware, name=settings.secret_header, secret=secret)
    app.state.hub = hub
    return app
