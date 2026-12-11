"""The hub's own credentials: one bearer token per device and the hub secret.

read_credential loads one credential file and checks it before the hub uses it. The value must be
at least MIN_CHARS characters of visible ASCII (no spaces, tabs, control characters or other bytes
that cannot go in an HTTP header), and the file must not be open to its group or other users
(access_problem). A bad file stops startup with a CredentialError that names the file and the
problem, never the content.

SecretFilter holds the exact values the hub loaded. The call pipeline runs every reply, error text,
audit record and logged traceback through it, so a credential that a tool happens to print (`cat` of
a token file, a library message quoting a header) reaches Claude, the log and the audit only as HIDDEN.
The audit's own redaction (ubique_hub.redact) looks for secret shapes; a bare 64-character hex token
has none, which is why the hub filters its own credentials by value.
"""

import errno
import json
import os
import re
import struct
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

MIN_CHARS = 32
"""The agent refuses a token shorter than this (agent/internal/server/server.go readToken)."""
OPEN_TO_OTHERS = 0o077
"""Mode bits that let the file's group or other users read, change or run it."""
HIDDEN = "[hidden Ubique credential]"

ACL_XATTR = "system.posix_acl_access"
"""Where Linux keeps a file's POSIX access list (ACL): a version, then (tag, permissions, id) entries."""
_ACL_VERSION = struct.pack("<I", 2)
_ACL_ENTRY = struct.Struct("<HHI")
_ACL_USER, _ACL_GROUP_OBJ, _ACL_GROUP, _ACL_MASK, _ACL_OTHER = 0x02, 0x04, 0x08, 0x10, 0x20

_VISIBLE_ASCII = re.compile(rb"[\x21-\x7e]+")
_SURROUNDING_SPACE = b" \t\r\n\x0b\x0c"


class CredentialError(Exception):
    """A credential file cannot be used. Stops startup; the message never includes the credential."""


def open_to_others(mode: int) -> bool:
    return bool(mode & OPEN_TO_OTHERS)


def read_credential(path: Path, label: str) -> str:
    """The credential in path, checked. label names it in messages ("the hub secret", "device vps token")."""
    try:
        problem = access_problem(path)
        data = path.read_bytes().strip(_SURROUNDING_SPACE)
    except OSError as e:
        raise CredentialError(f"cannot read {label} {path} ({e.strerror})") from None
    problem = problem or content_problem(data)
    if problem:
        raise CredentialError(f"{label} {path} {problem}")
    return data.decode("ascii")


def access_problem(path: Path) -> str | None:
    """How the file is open to more than its owner and the hub's own user; None when it is not.

    Without an access list (ACL) the mode bits say it. With one they do not: the group bits then hold
    the list's mask, so the list is read instead. systemd's LoadCredential= hands a service each
    credential as root's 0400 file plus a read entry for the service's user, which stat reports as
    0440. Raises OSError when the file cannot be examined.
    """
    acl = access_list(path)
    if acl is None:
        return mode_problem(path.stat().st_mode)
    if acl_lets_others_in(acl, os.geteuid()):
        return "has an access list (ACL) that lets its group or other users read or change it; remove it with setfacl -b"
    return None


def mode_problem(mode: int) -> str | None:
    if open_to_others(mode):
        return f"has mode {mode & 0o7777:04o}, so its group or other users can read or change it; chmod 600 it"
    return None


def access_list(path: Path) -> bytes | None:
    """The file's access list as the kernel stores it; None when it has none."""
    try:
        return os.getxattr(path, ACL_XATTR)
    except OSError as e:
        if e.errno in (errno.ENODATA, errno.ENOTSUP):
            return None
        raise


def acl_lets_others_in(acl: bytes, me: int) -> bool:
    """Whether an access list gives anyone but the file's owner and user `me` any access.

    An entry for another user, the owning group or another group counts only as far as the mask lets it
    through; the entry for everyone else is not masked. A list in a form the hub does not know counts
    as open.
    """
    if acl[:4] != _ACL_VERSION or (len(acl) - 4) % _ACL_ENTRY.size:
        return True
    entries = list(_ACL_ENTRY.iter_unpack(acl[4:]))
    mask = next((permissions for tag, permissions, _ in entries if tag == _ACL_MASK), 0o7)
    return any(_lets_others_in(tag, permissions, who, mask, me) for tag, permissions, who in entries)


def _lets_others_in(tag: int, permissions: int, who: int, mask: int, me: int) -> bool:
    if tag == _ACL_OTHER:
        return bool(permissions)
    if tag in (_ACL_GROUP_OBJ, _ACL_GROUP) or (tag == _ACL_USER and who != me):
        return bool(permissions & mask)
    return False


def content_problem(data: bytes) -> str | None:
    """What is wrong with a credential's bytes (surrounding whitespace already removed), described
    without quoting any of them; None when they are fine."""
    if not data:
        return "is empty"
    if not _VISIBLE_ASCII.fullmatch(data):
        return (
            "contains characters that cannot go in an HTTP header (a space, tab, control character or "
            "non-ASCII byte); a token or secret is visible ASCII only"
        )
    if len(data) < MIN_CHARS:
        return f"is shorter than {MIN_CHARS} characters"
    return None


class SecretFilter:
    """Replaces the exact values of the hub's credentials with HIDDEN, in text and in JSON values."""

    def __init__(self, values: Iterable[str] = ()) -> None:
        forms = {form for value in values if value for form in (value, json.dumps(value)[1:-1])}
        ordered = sorted(forms, key=len, reverse=True)
        self._pattern = re.compile("|".join(map(re.escape, ordered))) if ordered else None

    def text(self, text: str) -> str:
        return self._pattern.sub(HIDDEN, text) if self._pattern else text

    def value(self, value: Any) -> Any:
        """A copy of a JSON value with every string (object keys included) filtered."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, Mapping):
            return {self.value(key): self.value(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.value(item) for item in value]
        return value
