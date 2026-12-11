"""Hub-side settings that Claude can read with get_config and change with set_config_value.

These are Desktop Commander's own settings that live on the hub, not on a device: line limits for
reading and writing files. Device policy (allowedDirectories, blockedCommands) is not here; it is the
root-owned policy file on each device. Only changed values are saved, as JSON in the state directory,
so a later default change still reaches keys nobody set.

Keys are fixed here. To add one, add it to DEFAULTS with its check.
"""

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ubique_hub.config import ConfigError
from ubique_hub.errors import ToolInputError

FILE_NAME = "runtime-config.json"

DEFAULTS: dict[str, Any] = {"fileReadLineLimit": 1000, "fileWriteLineLimit": 50}


def _positive_int(key: str, value: Any) -> int:
    whole = isinstance(value, (int, float)) and not isinstance(value, bool) and float(value).is_integer()
    if not whole or value < 1:
        raise ToolInputError(f"{key} must be a positive integer, not {value!r}")
    return int(value)


_CHECKS: dict[str, Callable[[str, Any], Any]] = {"fileReadLineLimit": _positive_int, "fileWriteLineLimit": _positive_int}


def check_value(key: str, value: Any) -> Any:
    """The value to store for key, or ToolInputError naming the key and what it accepts."""
    if key not in DEFAULTS:
        raise ToolInputError(f"Unknown config key {key!r}. Hub keys: {', '.join(DEFAULTS)}")
    return _CHECKS[key](key, value)


class RuntimeConfig:
    def __init__(self, path: Path | None) -> None:
        """path is the JSON file to keep changes in (None keeps them in memory only)."""
        self.path = path
        self._changed: dict[str, Any] = self._load() if path is not None and path.exists() else {}

    def get(self, key: str) -> Any:
        return self._changed.get(key, DEFAULTS[key])

    def as_dict(self) -> dict[str, Any]:
        return DEFAULTS | self._changed

    def set(self, key: str, value: Any) -> None:
        """Validate and store a change; ToolInputError when the key or value is not allowed."""
        changed = self._changed | {key: check_value(key, value)}
        if self.path is not None:
            self._save(changed)
        self._changed = changed

    def _load(self) -> dict[str, Any]:
        assert self.path is not None
        try:
            data = json.loads(self.path.read_text())
            if not isinstance(data, dict):
                raise ToolInputError("the top level must be an object")
            return {key: check_value(key, value) for key, value in data.items()}
        except (OSError, ValueError, ToolInputError) as e:
            raise ConfigError(f"{self.path}: cannot use the saved hub settings ({e}); fix or remove the file") from None

    def _save(self, changed: dict[str, Any]) -> None:
        assert self.path is not None
        tmp = self.path.with_name(f".{self.path.name}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(changed, f, indent=1)
        os.replace(tmp, self.path)
