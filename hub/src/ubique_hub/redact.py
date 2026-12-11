"""Secret redaction for the audit log. Pure functions: text in, text out.

The audit sink runs every stored argument and output through these before it writes anything. What is
hidden (replaced with [REDACTED]; keys, quotes, separators and auth schemes stay so the text still reads):

- private key blocks (PEM, OpenSSH, PGP), whole, even when the END line was cut off;
- the value of a KEY=value, `key: value`, "key": "value" or `--key value` pair whose key looks secret
  (see looks_secret), including Authorization and Cookie headers and credentials in URLs;
- Bearer credentials and common token shapes (GitHub, Anthropic/OpenAI sk-, Slack, AWS, Google, GitLab,
  Tailscale, npm, Hugging Face, Stripe, JWTs) wherever they appear.

What stays: values that only point at a secret (`$TOKEN`, `$(cat token)`, `--token-file PATH`,
`TOKEN_LIMIT=200`), booleans and nulls, empty values, and `key: value` in the middle of a prose line.
Redaction is idempotent. It guards against accidents in the history; it cannot catch every secret.
"""

import re
from collections.abc import Mapping
from typing import Any

MARKER = "[REDACTED]"
KEY_MARKER = "[REDACTED PRIVATE KEY]"

SECRET_WORDS = frozenset(
    {
        "token", "secret", "secrets", "password", "passwd", "passphrase", "key", "apikey", "auth",
        "authorization", "cookie", "session", "sessionid", "credential", "credentials", "accesskey",
        "secretkey", "privatekey", "authtoken", "accesstoken", "refreshtoken", "clientsecret",
    }
)
"""A key containing one of these words names a secret..."""

REFERENCE_WORDS = frozenset(
    {"file", "path", "dir", "directory", "name", "url", "uri", "count", "limit", "length", "size", "type",
     "format", "sock", "socket"}
)
"""...unless it also contains one of these: then it names where a secret is or a fact about it."""

_KEY = r"[A-Za-z_][A-Za-z0-9_.-]*"
_SCHEME = r"(?>(?:(?i:bearer|basic|token|digest)[ \t]+)?)"
_VALUE = r"""(?P<value>\[REDACTED[^\]\n]*\]|"(?:[^"\\\n]|\\.)*"|'[^'\n]*'|(?!\$)[^\s"'`,;&|<>(){}\[\]]+)"""
_COLON = rf"(?P<sep>[ \t]*:[ \t]*{_SCHEME})"

_PRIVATE_KEY = re.compile(
    r"-----BEGIN[A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----END[A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)"
)

_COOKIE = re.compile(
    r"""(?im)(?:^[ \t]*|(?<=["']))(?P<key>(?:set-)?cookie)["']?[ \t]*:[ \t]*["']?(?P<value>(?!\$)[^\r\n"']+)"""
)

_PAIRS = [
    # KEY=value anywhere: shell, .env, INI, TOML, URL query strings, --flag=value
    re.compile(rf"(?<![A-Za-z0-9_.])(?P<key>{_KEY})(?P<sep>[ \t]*=(?!=)[ \t]*{_SCHEME}){_VALUE}"),
    # "key": value and 'key': value (JSON, Python dicts)
    re.compile(rf"""(?P<key>"{_KEY}"|'{_KEY}'){_COLON}{_VALUE}"""),
    # key: value at the start of a line (YAML, HTTP headers, .netrc-style lists)
    re.compile(rf"(?m)^[ \t]*(?:-[ \t]+)?(?P<key>{_KEY}){_COLON}{_VALUE}"),
    # "Header: value" right after a quote (curl -H "X-Api-Key: ...")
    re.compile(rf"""(?<=["'])(?P<key>{_KEY}){_COLON}{_VALUE}"""),
    # --key value on a command line
    re.compile(rf"(?<![A-Za-z0-9_.-])--(?P<key>{_KEY})(?P<sep>[ \t]+)(?!-){_VALUE}"),
]

_ANYWHERE = [
    # user:password@ in URLs
    re.compile(r"(?<=://)[^/\s:@]+:(?P<value>[^/\s@]+)(?=@)"),
    re.compile(r"(?i)\bbearer[ \t]+(?P<value>[A-Za-z0-9._~+/-]{16,}=*)"),
    re.compile(
        r"(?<![A-Za-z0-9_-])(?P<value>"
        r"gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|sk-[A-Za-z0-9_-]{20,}|[rs]k_live_[A-Za-z0-9]{20,}"
        r"|xox[abposr]-[A-Za-z0-9-]{10,}|(?:AKIA|ASIA)[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|glpat-[A-Za-z0-9_-]{20,}"
        r"|tskey-[A-Za-z0-9-]{20,}|npm_[A-Za-z0-9]{36}|hf_[A-Za-z0-9]{30,}"
        r"|eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
        r")(?![A-Za-z0-9_-])"
    ),
]

_KEPT_VALUES = frozenset({"true", "false", "null", "none", '""', "''"})


def key_words(key: str) -> list[str]:
    """The words of an identifier: "GITHUB_TOKEN", "apiKey", "APIKey" and "x-api-key" all split."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", key)
    spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", spaced)
    return [word for word in re.split(r"[^a-z0-9]+", spaced.lower()) if word]


def looks_secret(key: str) -> bool:
    """True when a key names a secret (GITHUB_TOKEN, apiKey, Authorization), not a reference to one
    (token_file, SSH_KEY_PATH) or something else that shares a word (max_tokens, monkey)."""
    words = set(key_words(key))
    return bool(words & SECRET_WORDS) and not words & REFERENCE_WORDS


def redact_text(text: str) -> str:
    """The text with secrets replaced by MARKER (private keys by KEY_MARKER)."""
    text = _PRIVATE_KEY.sub(KEY_MARKER, text)
    for pattern in (_COOKIE, *_PAIRS, *_ANYWHERE):
        text = pattern.sub(_redact_match, text)
    return text


def _redact_match(match: re.Match[str]) -> str:
    whole, value = match.group(0), match.group("value")
    keyed = "key" in match.re.groupindex
    if (keyed and not looks_secret(match.group("key").strip("\"'"))) or _kept(value):
        return whole
    start, end = match.start("value") - match.start(), match.end("value") - match.start()
    return whole[:start] + _masked(value) + whole[end:]


def _kept(value: str) -> bool:
    return value.startswith("[REDACTED") or value.lower() in _KEPT_VALUES


def _masked(value: str) -> str:
    quote = value[0]
    if quote in "\"'" and len(value) >= 2 and value[-1] == quote:
        return f"{quote}{MARKER}{quote}"
    return MARKER


def redact_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """A redacted copy of a tool call's arguments. The top-level names come from the tool's schema and
    are not secrets (set_config_value's "key" names a config key), so only their values are scanned;
    inside nested objects, a secret-looking key also hides its value."""
    return {name: redact_value(value) for name, value in arguments.items()}


def redact_value(value: Any) -> Any:
    """A redacted copy of a JSON value: strings scanned as text, objects and arrays walked."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {key: _redact_entry(str(key), item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    return value


def _redact_entry(key: str, value: Any) -> Any:
    scalar = isinstance(value, (str, int, float)) and not isinstance(value, bool)
    if scalar and value != "" and looks_secret(key):
        return MARKER
    return redact_value(value)
