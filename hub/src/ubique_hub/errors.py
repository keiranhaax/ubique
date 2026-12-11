"""Typed errors. Every HubError's message is written for Claude: the call pipeline returns str(error)
as the text of an MCP tool error (isError), with no stack trace.

Tool modules raise ToolInputError for arguments they cannot use. The agent client raises one AgentError
subclass per agent error code (agent/internal/server/errors.go), plus DeviceOffline when the device
cannot be reached and AgentProtocolError when its reply makes no sense. An AgentError keeps the agent's
code, HTTP status and any partial result the agent sent with the error (edit_text near misses, process
input after the session ended).
"""

from typing import Any, ClassVar


class HubError(Exception):
    """Base class: an error whose message is safe and useful to show to Claude."""


class ToolInputError(HubError):
    """The arguments do not fit the tool (schema violations, values out of range)."""


class DeviceSelectionError(HubError):
    """deviceId is unknown, the device is not online, or deviceId is needed and missing."""


class BudgetExceeded(HubError):
    """The call used up its wall-time budget."""


class AgentError(HubError):
    """An error reply from a device agent, or a failure to reach it."""

    code: ClassVar[str] = "agent_error"
    hint: ClassVar[str] = ""

    def __init__(self, device_id: str, message: str, *, status: int | None = None, result: Any = None):
        self.device_id = device_id
        self.agent_message = message
        self.status = status
        self.result = result
        super().__init__(self.render())

    def render(self) -> str:
        text = f'Device "{self.device_id}": {self.agent_message}'
        return f"{text}. {self.hint}" if self.hint else text


class AgentBadRequest(AgentError):
    code = "bad_request"


class AgentAuthError(AgentError):
    code = "unauthorized"
    hint = "The hub's token for this device does not match the agent's; fix the device credential on the hub"


class SourceNotAllowed(AgentAuthError):
    code = "source_not_allowed"
    hint = "The agent does not accept requests from the hub's address; check allowed_sources in its config"


class DeviceDisabled(AgentError):
    code = "disabled"


class PolicyDenied(AgentError):
    code = "denied"
    hint = "The device's own policy file sets this; the hub cannot change it"


class Conflict(AgentError):
    code = "conflict"
    hint = "The file changed since it was read; read it again before writing"


class AlreadyExists(AgentError):
    code = "exists"


class BinaryContent(AgentError):
    code = "binary"


class NoMatch(AgentError):
    code = "no_match"


class CountMismatch(AgentError):
    code = "count_mismatch"


class NoSession(AgentError):
    code = "no_session"
    hint = "It may have finished and been cleaned up; list_sessions and list_searches show what exists"


class TooManySessions(AgentError):
    code = "too_many_sessions"
    hint = "End one with force_terminate or stop_search first"


class Unavailable(AgentError):
    code = "unavailable"


class NotFound(AgentError):
    code = "not_found"


class PermissionDenied(AgentError):
    code = "permission"
    hint = "The device's user has no permission for this path"


class AgentTimeout(AgentError):
    code = "timeout"
    hint = "Run long work as a process: start_process, then read_process_output later"


class AgentRestarted(AgentError):
    code = "agent_restarted"
    hint = "Its process and search sessions are gone; start a new one"


class ProcessExited(AgentError):
    code = "exited"
    hint = "The process has ended, and its PID may belong to another program now, so nothing was signalled"


class AgentInternalError(AgentError):
    code = "internal"


class DeviceOffline(AgentError):
    code = "offline"
    hint = "Check list_devices; the device may be asleep, shut down or off the tailnet"


class AgentProtocolError(AgentError):
    code = "protocol"
    hint = "The agent's reply was not what the hub expected; check that agent and hub versions match"


AGENT_ERRORS: dict[str, type[AgentError]] = {
    cls.code: cls
    for cls in (
        AgentBadRequest,
        AgentAuthError,
        SourceNotAllowed,
        DeviceDisabled,
        PolicyDenied,
        Conflict,
        AlreadyExists,
        BinaryContent,
        NoMatch,
        CountMismatch,
        NoSession,
        TooManySessions,
        Unavailable,
        NotFound,
        PermissionDenied,
        AgentTimeout,
        AgentRestarted,
        ProcessExited,
        AgentInternalError,
    )
}
"""Agent error code (from the agent's JSON error body) to the exception the hub raises for it."""
