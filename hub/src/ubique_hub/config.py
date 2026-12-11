"""Hub settings, parsed once at startup from the TOML file given by --config.

Every key is optional and flat (no tables). Unknown keys and wrong types stop startup with a message
that names the file and the key. `state_dir` and `credentials_dir` default to systemd's
`$STATE_DIRECTORY` and `$CREDENTIALS_DIRECTORY`, so the installed unit needs no paths in its config.
"""

import os
import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any


MAX_WALL_TIME_S = 240
MAX_RESPONSE_CHARS = 150_000


class ConfigError(Exception):
    """The hub cannot start with this configuration. The message says what to fix."""


@dataclass(frozen=True)
class Budgets:
    """Per-call limits. Claude's own limits are 240 s and about 150,000 characters per call."""

    wall_time_s: float = 60.0
    response_chars: int = 100_000


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    mcp_path: str
    secret_header: str
    secret_credential: str
    devices_file: Path
    state_dir: Path
    credentials_dir: Path
    poll_interval_s: float
    budgets: Budgets

    def credential_path(self, name: str) -> Path:
        """The path of a credential file, by its file name inside the credentials directory."""
        if not is_plain_file_name(name):
            raise ConfigError(f"credential name {name!r} must be a plain file name")
        return self.credentials_dir / name


_DEFAULTS: dict[str, Any] = {
    "host": "127.0.0.1",
    "port": 3490,
    "mcp_path": "/mcp",
    "secret_header": "X-Ubique-Hub-Secret",
    "secret_credential": "hub_secret",
    "devices_file": "/etc/ubique-hub/devices.yaml",
    "state_dir": None,
    "credentials_dir": None,
    "poll_interval_s": 30.0,
    "wall_time_s": 60.0,
    "response_chars": 100_000,
}

_TYPES: dict[str, type] = {
    "host": str,
    "port": int,
    "mcp_path": str,
    "secret_header": str,
    "secret_credential": str,
    "devices_file": str,
    "state_dir": str,
    "credentials_dir": str,
    "poll_interval_s": float,
    "wall_time_s": float,
    "response_chars": int,
}

_TYPE_NAMES = {str: "a string", int: "an integer", float: "a number"}

_ENV_DIRS = {
    "state_dir": ("STATE_DIRECTORY", "StateDirectory="),
    "credentials_dir": ("CREDENTIALS_DIRECTORY", "LoadCredential="),
}

_HEADER_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")

_RULES: list[tuple[str, Callable[[Any], bool], str]] = [
    ("port", lambda v: 1 <= v <= 65535, "port must be between 1 and 65535"),
    ("mcp_path", lambda v: v.startswith("/"), "mcp_path must start with '/'"),
    ("secret_header", lambda v: bool(_HEADER_NAME.match(v)), "secret_header is not a valid HTTP header name"),
    ("secret_credential", lambda v: is_plain_file_name(v), "secret_credential must be a plain file name"),
    ("poll_interval_s", lambda v: v > 0, "poll_interval_s must be greater than 0"),
    ("wall_time_s", lambda v: v > 0, "wall_time_s must be greater than 0"),
    (
        "wall_time_s",
        lambda v: v <= MAX_WALL_TIME_S,
        f"wall_time_s must be at most {MAX_WALL_TIME_S} (Claude's own limit per call)",
    ),
    ("response_chars", lambda v: v >= 1000, "response_chars must be at least 1000"),
    (
        "response_chars",
        lambda v: v <= MAX_RESPONSE_CHARS,
        f"response_chars must be at most {MAX_RESPONSE_CHARS} (about Claude's own limit per call)",
    ),
]


def is_plain_file_name(name: str) -> bool:
    """True for a single path component such as "vps.token": no separators, not "." or ".."."""
    return bool(name) and name not in (".", "..") and "/" not in name and "\0" not in name


def load_settings(
    path: Path | None,
    env: Mapping[str, str] = os.environ,
    overrides: Mapping[str, Any] | None = None,
) -> Settings:
    """Read the config file (or only defaults when path is None), apply overrides, and validate."""
    source = str(path) if path is not None else "hub settings"
    raw = _read_toml(path) if path is not None else {}
    try:
        values = _complete(_DEFAULTS | raw | dict(overrides or {}), env)
        return _build(values)
    except ConfigError as e:
        raise ConfigError(f"{source}: {e}") from None


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text())
    except OSError as e:
        raise ConfigError(f"{path}: cannot read the config file ({e.strerror})") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: this file is not valid TOML ({e})") from None


def _complete(values: dict[str, Any], env: Mapping[str, str]) -> dict[str, Any]:
    for key in values:
        if key not in _DEFAULTS:
            raise ConfigError(f"unknown setting {key!r}; known settings: {', '.join(_DEFAULTS)}")
    for key, (variable, directive) in _ENV_DIRS.items():
        if values[key] is None:
            values[key] = _env_dir(env, key, variable, directive)
    for key, value in values.items():
        _check_type(key, value)
    for key, ok, message in _RULES:
        if not ok(values[key]):
            raise ConfigError(message)
    return values


def _env_dir(env: Mapping[str, str], key: str, variable: str, directive: str) -> str:
    value = env.get(variable, "").split(":")[0]
    if not value:
        raise ConfigError(f"{key} is not set: set it in the config file, or run under systemd with {directive}")
    return value


def _check_type(key: str, value: Any) -> None:
    kind = _TYPES[key]
    numeric = isinstance(value, (int, float)) and not isinstance(value, bool)
    ok = {str: isinstance(value, str), int: numeric and isinstance(value, int), float: numeric}[kind]
    if not ok:
        raise ConfigError(f"{key} must be {_TYPE_NAMES[kind]}")
    if kind is str and not value:
        raise ConfigError(f"{key} must not be empty")


def _build(v: dict[str, Any]) -> Settings:
    return Settings(
        host=v["host"],
        port=v["port"],
        mcp_path=v["mcp_path"],
        secret_header=v["secret_header"],
        secret_credential=v["secret_credential"],
        devices_file=Path(v["devices_file"]).expanduser(),
        state_dir=Path(v["state_dir"]).expanduser(),
        credentials_dir=Path(v["credentials_dir"]).expanduser(),
        poll_interval_s=float(v["poll_interval_s"]),
        budgets=Budgets(wall_time_s=float(v["wall_time_s"]), response_chars=v["response_chars"]),
    )
