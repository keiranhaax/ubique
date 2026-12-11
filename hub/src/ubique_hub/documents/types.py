"""The converter contract, shared by the hub process and the sandbox worker.

A converter is a plain function in a `ubique_hub.documents` module that runs only inside the worker:

    def some_converter(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted: ...

The hub process calls it with `await run_job("<module>.<function>", inputs, params, budget)` (sandbox.py).
Every error here is a HubError, so the call pipeline shows its message to Claude as it is.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ubique_hub.errors import HubError


@dataclass(frozen=True)
class Converted:
    data: Any = None
    """JSON-serialisable, returned to the hub process."""
    files: Mapping[str, bytes] = field(default_factory=dict)
    """Named byte outputs (a rendered PDF, a repacked DOCX, an image). Keys are plain names:
    [A-Za-z0-9._-], at most 64 characters."""


class ConversionError(HubError):
    """An expected failure (a damaged file, an unsupported feature); its message is shown to Claude."""


class SandboxError(HubError):
    """Timeout, limit, crash, or the sandbox is not available. The message is written for Claude."""

    worker_stderr: bytes = b""
    """The end of the worker's stderr, for debugging only: never shown to Claude, never logged, because a
    library may have printed document content there."""


class SandboxUnavailable(SandboxError):
    """A lockdown step failed (or the kernel lacks Landlock or seccomp); the converter never ran."""


class SandboxTimeout(SandboxError):
    """The call's wall-time budget ran out; the worker's process group was killed."""


class SandboxBusy(SandboxError):
    """Every job slot stayed taken until the call's time ran out."""


class SandboxLimit(SandboxError):
    """The input, the output, the worker's memory or a file it wrote went over a limit."""


class SandboxCrashed(SandboxError):
    """The worker died from a signal (a crash, a seccomp kill, the CPU limit) or ended without a result."""


class ConverterFailed(SandboxError):
    """The converter raised something other than ConversionError (a bug, or a document it cannot handle).
    Claude gets one fixed message; the hub's log gets the exception type and frames."""
