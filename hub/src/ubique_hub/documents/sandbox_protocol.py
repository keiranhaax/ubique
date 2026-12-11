"""What passes between the hub and a worker: names, the job request and the result frame.

Shared by both sides, standard library only. The hub writes `request.json` and the inputs (`in/<name>`)
into the job directory; the worker answers with one frame on its result pipe:

    b"UBQ1" | header length (4 bytes, big-endian) | header (JSON) | the files' bytes, in header order

The header always has "status"; "ok" adds "data" and "files" ([name, size] pairs).

The hub treats the worker as hostile: decode_frame refuses a header over MAX_HEADER bytes before reading
it, one nested deeper than MAX_DEPTH (without recursion, so the hub's stack and memory stay bounded), and
a status whose fields (FIELDS) have the wrong types. Each is a ProtocolError: the worker sent no usable
result. A frame counts only with the exit status the worker gives it (exit_code).
"""

import json
import re
from collections.abc import Callable, Mapping
from typing import Any

MAGIC = b"UBQ1"
HEAD = len(MAGIC) + 4
PLAIN_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
CONVERTER_NAME = re.compile(r"([A-Za-z][A-Za-z0-9_]*)\.([A-Za-z][A-Za-z0-9_]*)")
REQUEST_FILE = "request.json"
INPUT_DIR = "in"
MAX_HEADER = 4 << 20
"""Bytes of the result header (Converted.data as JSON, the file list, the status). The largest real header
in the test suite is 305,202 bytes (pdf_read on thousands of pages); converters cap their text at the
response limit (150,000 characters at most), which as JSON is at most 1.8 MB (\\u escapes of
astral characters, 12 bytes each). Parsing a header can take about 25 times its size in memory."""
MAX_DEPTH = 32
"""Levels of nesting in the result header (the header itself is one). The deepest real header in the
test suite has 6 (pdf_write and pdf_read replies)."""
MAX_MESSAGE = 2000
"""Characters of a conversion_error or bad_converter message."""
MAX_FRAMES = 25
"""Traceback frames in a converter_failed result (the innermost ones)."""
UNAVAILABLE_EXIT = 3
"""The worker's exit status after an "unavailable" frame; every other frame ends with 0."""


class ProtocolError(Exception):
    """A frame or request that does not follow this module."""


def is_plain_name(name: object) -> bool:
    """An input or output name: [A-Za-z0-9._-], 1 to 64 characters, not "." or ".."."""
    return isinstance(name, str) and bool(PLAIN_NAME.fullmatch(name)) and name not in (".", "..")


def is_sandbox_module(module: str) -> bool:
    """The sandbox's own modules, which never hold a converter."""
    return module in ("worker", "types") or module.startswith(("sandbox", "lockdown"))


def split_converter(name: object) -> tuple[str, str]:
    """(module, function) of a converter name "<module>.<function>" in ubique_hub.documents. Raises
    ValueError for any other form, a private name, or one of the sandbox's own modules."""
    match = CONVERTER_NAME.fullmatch(name) if isinstance(name, str) else None
    if match is None or is_sandbox_module(match[1]):
        raise ValueError(f"{name!r} is not a converter name (<module>.<function> in ubique_hub.documents)")
    return match[1], match[2]


def encode_request(converter: str, params: Mapping[str, Any], inputs: list[str]) -> bytes:
    """The request file. Raises ValueError when params are not JSON."""
    try:
        return json.dumps({"converter": converter, "params": dict(params), "inputs": inputs}).encode()
    except (TypeError, ValueError) as e:
        raise ValueError(f"converter params must be JSON-serialisable: {e}") from None


def decode_request(raw: bytes) -> tuple[str, dict[str, Any], list[str]]:
    request = json.loads(raw)
    names = request["inputs"]
    if not all(is_plain_name(n) for n in names):
        raise ProtocolError("the request names an input that is not a plain name")
    return request["converter"], request["params"], names


def encode_frame(header: Mapping[str, Any], files: Mapping[str, bytes] | None = None) -> bytes:
    files = files or {}
    head = json.dumps({**header, "files": [[name, len(data)] for name, data in files.items()]}).encode()
    return b"".join([MAGIC, len(head).to_bytes(4, "big"), head, *files.values()])


def exit_code(status: str) -> int:
    """The exit status a worker ends with after a frame of this status."""
    return UNAVAILABLE_EXIT if status == "unavailable" else 0


def decode_frame(frame: bytes) -> tuple[dict[str, Any], dict[str, bytes]]:
    """(header, files) from a frame. Raises ProtocolError for anything malformed."""
    if len(frame) < HEAD or not frame.startswith(MAGIC):
        raise ProtocolError("the worker sent no result")
    size = int.from_bytes(frame[len(MAGIC) : HEAD], "big")
    if size > MAX_HEADER:
        raise ProtocolError(f"the worker's result header is larger than {MAX_HEADER} bytes")
    header = parse_header(frame[HEAD : HEAD + size])
    return header, split_files(header["files"], frame, HEAD + size)


def parse_header(raw: bytes) -> dict[str, Any]:
    try:
        header = json.loads(raw)
    except (ValueError, RecursionError):
        raise ProtocolError("the worker's result header is not JSON, or nested too deep to read") from None
    if not isinstance(header, dict) or not isinstance(header.get("status"), str) or not isinstance(header.get("files"), list):
        raise ProtocolError("the worker's result header has no status or file list")
    check_depth(header)
    check_fields(header)
    return header


def check_depth(value: Any) -> None:
    """Refuse a value nested deeper than MAX_DEPTH, one level at a time (no recursion)."""
    level = [value]
    for _ in range(MAX_DEPTH):
        level = [child for item in level for child in containers_in(item)]
        if not level:
            return
    raise ProtocolError(f"the worker's result header is nested deeper than {MAX_DEPTH} levels")


def containers_in(value: dict[str, Any] | list[Any]) -> list[Any]:
    items = value.values() if isinstance(value, dict) else value
    return [item for item in items if isinstance(item, dict | list)]


def is_text(value: Any) -> bool:
    return isinstance(value, str)


def is_text_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


FIELDS: dict[str, dict[str, Callable[[Any], bool]]] = {
    "conversion_error": {"message": is_text},
    "bad_converter": {"message": is_text},
    "unavailable": {"step": is_text, "reason": is_text},
    "converter_failed": {"error": is_text, "frames": is_text_list},
}
"""The fields each failure status must carry, as the worker writes them."""


def check_fields(header: dict[str, Any]) -> None:
    for name, valid in FIELDS.get(header["status"], {}).items():
        if not valid(header.get(name)):
            raise ProtocolError(f"the worker's {header['status']} result has no valid {name}")


def split_files(entries: list[Any], frame: bytes, start: int) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for entry in entries:
        name, size = check_entry(entry)
        if name in files:
            raise ProtocolError("the worker's result lists a file twice")
        files[name] = frame[start : start + size]
        start += size
    if start != len(frame):
        raise ProtocolError("the worker's result does not match its file list")
    return files


def check_entry(entry: Any) -> tuple[str, int]:
    ok = isinstance(entry, list) and len(entry) == 2 and is_plain_name(entry[0])
    if not ok or not isinstance(entry[1], int) or isinstance(entry[1], bool) or entry[1] < 0:
        raise ProtocolError("the worker's result lists a file with a bad name or size")
    return entry[0], entry[1]
