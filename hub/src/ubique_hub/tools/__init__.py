"""The tool registry. Each tool module declares its tools with the @tool decorator:

    from ubique_hub.tools import ToolCall, tool

    @tool("get_file_info")
    async def get_file_info(call: ToolCall) -> str:
        info = await call.client.fs_stat(call.budget, path=call.arguments["path"])
        return format_info(info)

The name must be a tool in reference.json. The description and input schema come from there: the schema
follows Desktop Commander's interface (names, parameters, types, defaults), and the descriptions are
Ubique's own. A module registers its tools when server.py imports it.

Device tools (the default whenever the reference schema has a deviceId property) get the resolved
device as call.device and its client as call.client; deviceId is removed from call.arguments. Pass
on_device=False for a tool that runs on the hub: deviceId, if sent, then stays in call.arguments for
the tool to interpret (resolve it with `await call.hub.registry.acquire(device_id)` if needed). A hub
tool that then works on that device reports it with `call.route_to(device)`, so the audit names it.

A handler returns a string (sent as one text block) or a list of MCP content blocks. It raises
ToolInputError or lets AgentError subclasses through for failures; the pipeline turns them into MCP
tool errors and audits the call. Handlers never record to the audit sink themselves.
"""

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import mcp_types as t

from ubique_hub.budget import Budget, ContentBlock
from ubique_hub.devices import Device

if TYPE_CHECKING:
    from ubique_hub.agent_client import AgentClient
    from ubique_hub.context import HubContext

REFERENCE_FILE = Path(__file__).with_name("reference.json")

ToolOutput = str | Sequence[ContentBlock]


@dataclass(frozen=True)
class ToolCall:
    """One tool call, as a handler sees it."""

    tool: str
    arguments: Mapping[str, Any]
    """Validated against the tool's input schema. deviceId is removed for device tools."""
    budget: Budget
    hub: "HubContext"
    device: Device | None = None
    """The resolved device for device tools; None for hub tools."""
    routed_device: Device | None = field(default=None, init=False, compare=False)
    """For hub tools that pick a device themselves (route_to); the audit records it."""

    def route_to(self, device: Device) -> None:
        """Record the device a hub tool sent this call to, once, so the audit names it. Device tools
        already have call.device and must not call this."""
        if self.device is not None:
            raise RuntimeError(f"{self.tool} is a device tool; it runs on {self.device.id} already")
        if self.routed_device is not None:
            raise RuntimeError(f"{self.tool} is already routed to {self.routed_device.id}")
        object.__setattr__(self, "routed_device", device)  # frozen dataclass: set once, here only

    @property
    def client(self) -> "AgentClient":
        """The AgentClient for call.device."""
        if self.device is None:
            raise RuntimeError(f"{self.tool} is a hub tool (on_device=False) and has no device client")
        return self.hub.registry.client(self.device.id)


Handler = Callable[[ToolCall], Awaitable[ToolOutput]]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: Mapping[str, Any]
    handler: Handler
    on_device: bool

    def to_mcp(self) -> t.Tool:
        return t.Tool(name=self.name, description=self.description, inputSchema=dict(self.input_schema))


@dataclass(frozen=True)
class ReferenceTool:
    name: str
    description: str
    input_schema: Mapping[str, Any]


@cache
def reference_tools() -> dict[str, ReferenceTool]:
    """The tools the hub may advertise, by name, in reference order."""
    data = json.loads(REFERENCE_FILE.read_text())
    return {
        item["name"]: ReferenceTool(item["name"], item["description"], item["inputSchema"]) for item in data["tools"]
    }


_REGISTRY: dict[str, ToolSpec] = {}


def tool(name: str, *, on_device: bool | None = None) -> Callable[[Handler], Handler]:
    """Register the decorated coroutine as the implementation of reference tool `name`."""
    reference = reference_tools().get(name)
    if reference is None:
        raise ValueError(f"{name!r} is not a tool in {REFERENCE_FILE.name}; the hub only serves reference tools")
    if on_device is None:
        on_device = "deviceId" in reference.input_schema.get("properties", {})

    def register(handler: Handler) -> Handler:
        if name in _REGISTRY:
            raise ValueError(f"tool {name!r} is registered twice")
        _REGISTRY[name] = ToolSpec(name, reference.description, reference.input_schema, handler, on_device)
        return handler

    return register


def registered_tools() -> dict[str, ToolSpec]:
    """Every registered tool, in reference order."""
    return {name: _REGISTRY[name] for name in reference_tools() if name in _REGISTRY}
