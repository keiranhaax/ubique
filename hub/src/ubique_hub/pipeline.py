"""The call pipeline: every MCP tools/call goes through run_tool.

1. Inside the wall-time budget (cancelled when it runs out): check the arguments against the tool's
   input schema; for device tools, resolve deviceId (DC's rule, see Registry.resolve) and drop it from
   the arguments; run the handler in a room scope (documents/room.py), so the room it took for document
   bytes is given back however the call ends.
2. Turn HubErrors into MCP tool errors (isError, the error's message, no stack trace). Any other
   exception is a hub bug: it is logged with its traceback and Claude sees only its type.
3. Hide the hub's own credentials (HubContext.secrets) in the reply, then cap it at the response
   budget. Both apply to errors as much as to results; unknown_tool does the same for a name the hub
   does not serve.
4. Send one CallRecord to the audit sink, and log one line without arguments. The record's arguments
   and result have the credentials hidden too, and its device is an enrolled device id, UNKNOWN_DEVICE
   for a deviceId that names no enrolled device, or None when no deviceId was sent.
"""

import asyncio
import json
import logging
import traceback
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from typing import Any

import mcp_types as t
from jsonschema import validators

from ubique_hub.audit import AuditSink, CallRecord
from ubique_hub.budget import Budget, ContentBlock, cap_blocks
from ubique_hub.context import HubContext
from ubique_hub.credentials import SecretFilter
from ubique_hub.documents import room
from ubique_hub.errors import DeviceOffline, HubError, ToolInputError
from ubique_hub.tools import ToolCall, ToolOutput, ToolSpec

log = logging.getLogger(__name__)

UNKNOWN_DEVICE = "(unknown deviceId)"
"""The audited device of a call whose deviceId names no enrolled device: never the caller's text."""
SHOWN_NAME_CHARS = 100
"""How much of an unknown tool's name the reply repeats."""


@dataclass(frozen=True)
class Outcome:
    blocks: list[ContentBlock]
    ok: bool


@dataclass
class Attempt:
    """How far a call got: its ToolCall once the arguments and device were accepted."""

    call: ToolCall | None = None


async def run_tool(hub: HubContext, spec: ToolSpec, arguments: Mapping[str, Any] | None) -> t.CallToolResult:
    started_at = datetime.now(UTC)
    budget = Budget.start(hub.settings.budgets)
    sent = dict(arguments or {})
    attempt = Attempt()
    outcome = await _run(hub, spec, sent, budget, attempt)
    blocks = finish(hub.secrets, outcome.blocks, budget.response_chars)
    device_id = audited_device(attempt.call, sent, enrolled(hub))
    duration_ms = int(budget.elapsed_s() * 1000)
    arguments_kept = hub.secrets.value(sent)
    record = CallRecord(started_at, spec.name, device_id, arguments_kept, summarize(blocks), duration_ms, outcome.ok)
    await _audit(hub.audit, record)
    log.info("%s device=%s ok=%s %dms", spec.name, device_id, outcome.ok, duration_ms)
    return t.CallToolResult(content=blocks, is_error=not outcome.ok)


def unknown_tool(hub: HubContext, name: str, served: Collection[str]) -> t.CallToolResult:
    """The reply to a tools/call for a tool the hub does not serve, within the response budget."""
    shown = name if len(name) <= SHOWN_NAME_CHARS else name[:SHOWN_NAME_CHARS] + "…"
    text = f"Unknown tool {shown!r}. This hub serves: {', '.join(served)}."
    blocks = finish(hub.secrets, _failure(text).blocks, hub.settings.budgets.response_chars)
    return t.CallToolResult(content=blocks, is_error=True)


def requested_device(sent: Mapping[str, Any]) -> str | None:
    """The deviceId Claude asked for: a non-empty string, else None. Caller text: for routing only,
    never for the audit (see audited_device)."""
    value = sent.get("deviceId")
    return value if isinstance(value, str) and value else None


def enrolled(hub: HubContext) -> set[str]:
    return {device.id for device in hub.registry.devices}


def audited_device(call: ToolCall | None, sent: Mapping[str, Any], enrolled_ids: Collection[str]) -> str | None:
    """The device to audit: the resolved device of a device tool, else the device a hub tool routed to
    (ToolCall.route_to), else the deviceId Claude sent when it names an enrolled device. A deviceId that
    names none is UNKNOWN_DEVICE; no deviceId (or an empty one) is None."""
    device = (call.device or call.routed_device) if call else None
    if device:
        return device.id
    value = sent.get("deviceId")
    if value is None or value == "":
        return None
    return value if isinstance(value, str) and value in enrolled_ids else UNKNOWN_DEVICE


async def _run(hub: HubContext, spec: ToolSpec, sent: dict[str, Any], budget: Budget, attempt: Attempt) -> Outcome:
    try:
        output = await asyncio.wait_for(_attempt(hub, spec, sent, budget, attempt), timeout=budget.remaining_s())
        return Outcome(to_blocks(output), ok=True)
    except HubError as e:
        _note_offline(hub, e)
        return _failure(str(e))
    except TimeoutError:
        return _failure(str(budget.exceeded()))
    except Exception as e:
        _log_bug(hub.secrets, spec.name, e)
        return _failure(f"Internal hub error in {spec.name} ({type(e).__name__}). The details are in the hub's log.")


async def _attempt(hub: HubContext, spec: ToolSpec, sent: dict[str, Any], budget: Budget, attempt: Attempt) -> ToolOutput:
    attempt.call = await _prepare(hub, spec, sent, budget)
    with room.scope():
        return await spec.handler(attempt.call)


async def _prepare(hub: HubContext, spec: ToolSpec, sent: dict[str, Any], budget: Budget) -> ToolCall:
    check_arguments(spec.name, spec.input_schema, sent)
    if not spec.on_device:
        return ToolCall(spec.name, sent, budget, hub)
    device = await hub.registry.acquire(sent.get("deviceId"))
    arguments = {k: v for k, v in sent.items() if k != "deviceId"}
    return ToolCall(spec.name, arguments, budget, hub, device)


def check_arguments(tool: str, schema: Mapping[str, Any], arguments: Mapping[str, Any]) -> None:
    """Raise ToolInputError listing every way the arguments break the input schema."""
    problems = sorted(_describe(e) for e in _validator(json.dumps(schema, sort_keys=True)).iter_errors(arguments))
    if problems:
        raise ToolInputError(f"Invalid arguments for {tool}: {'; '.join(problems)}")


@cache
def _validator(schema_json: str) -> Any:
    schema = json.loads(schema_json)
    return validators.validator_for(schema)(schema)


def _describe(error: Any) -> str:
    where = ".".join(str(p) for p in error.absolute_path)
    return f"{where}: {error.message}" if where else error.message


def to_blocks(output: ToolOutput) -> list[ContentBlock]:
    if isinstance(output, str):
        return [t.TextContent(type="text", text=output)]
    return list(output)


def finish(secrets: SecretFilter, blocks: list[ContentBlock], limit: int) -> list[ContentBlock]:
    """The reply as Claude gets it: credentials hidden in every text block, then capped at limit."""
    return cap_blocks([hide_in_block(secrets, block) for block in blocks], limit)


def hide_in_block(secrets: SecretFilter, block: ContentBlock) -> ContentBlock:
    if not isinstance(block, t.TextContent):
        return block
    text = secrets.text(block.text)
    return block if text == block.text else block.model_copy(update={"text": text})


def summarize(blocks: list[ContentBlock]) -> str:
    """The audit text for a response: text as is, other blocks as a short marker."""
    return "\n".join(_summary(b) for b in blocks)


def _summary(block: ContentBlock) -> str:
    if isinstance(block, t.TextContent):
        return block.text
    if isinstance(block, t.ImageContent):
        return f"[{block.mime_type} image, {len(block.data)} base64 characters]"
    return f"[{block.type} content]"


def _failure(message: str) -> Outcome:
    return Outcome([t.TextContent(type="text", text=message)], ok=False)


def _note_offline(hub: HubContext, error: HubError) -> None:
    if isinstance(error, DeviceOffline):
        hub.registry.mark_unreachable(error.device_id, error.agent_message)


def _log_bug(secrets: SecretFilter, tool: str, error: Exception) -> None:
    """Log a hub bug with its traceback, the hub's credentials hidden in it."""
    trace = "".join(traceback.format_exception(error))
    log.error("tool %s failed:\n%s", tool, secrets.text(trace))


async def _audit(sink: AuditSink, record: CallRecord) -> None:
    try:
        await sink.record(record)
    except Exception:
        log.exception("audit sink failed to record a %s call", record.tool)
