"""HubContext: the long-lived pieces of a running hub, handed to every tool call as `call.hub`."""

from dataclasses import dataclass, field

from ubique_hub.audit import AuditSink
from ubique_hub.config import Settings
from ubique_hub.credentials import SecretFilter
from ubique_hub.registry import Registry
from ubique_hub.runtime_config import RuntimeConfig


@dataclass(frozen=True)
class HubContext:
    settings: Settings
    """Startup settings (frozen)."""
    registry: Registry
    """Device status, resolution and one AgentClient per device."""
    audit: AuditSink
    """The audit sink. Tools may query it (get_recent_tool_calls) but never record to it."""
    runtime: RuntimeConfig
    """Hub-side settings Claude can read and change (get_config / set_config_value)."""
    secrets: SecretFilter = field(default_factory=SecretFilter)
    """The hub secret and device tokens, by value; the pipeline hides them in replies, logs and the audit."""

    async def aclose(self) -> None:
        await self.registry.aclose()
        await self.audit.close()
