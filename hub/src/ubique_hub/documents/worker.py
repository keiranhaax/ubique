"""The sandbox worker: one process per job, started by sandbox.py as

    python -I -B -m ubique_hub.documents.worker --job-dir DIR --parent PID --cpu S --memory B --file-size B --open-files N

It moves its result pipe off stdout (so a converter's print cannot corrupt it), locks itself down
(lockdown.apply), and only then reads request.json and the inputs, imports the converter's module and
calls it. It answers with one frame (sandbox_protocol) and exits. Every outcome is a frame:

ok                 the converter returned a Converted
conversion_error   it raised ConversionError: the message goes to Claude (the hub escapes unprintable
                   characters other than newline and tab)
converter_failed   any other exception: its type and frames (never its message) for the hub's log
memory, file_size  MemoryError, or a file over the file-size limit (EFBIG)
bad_converter      the name is not a public function of a ubique_hub.documents module
unavailable        a lockdown step failed; nothing was read or imported
"""

import errno
import importlib
import json
import os
import sys
import traceback
from collections.abc import Callable, Mapping, Sequence
from types import FunctionType
from typing import Any

from ubique_hub.documents import lockdown, sandbox_protocol
from ubique_hub.documents.sandbox_protocol import INPUT_DIR, REQUEST_FILE
from ubique_hub.documents.types import ConversionError, Converted

PACKAGE = "ubique_hub.documents"


class UnknownConverter(Exception):
    pass


class BadResult(Exception):
    """The converter returned something that is not a valid Converted."""


def main() -> None:
    result_fd = os.dup(1)
    os.dup2(2, 1)
    code = serve(sys.argv[1:], result_fd, lockdown.apply)
    sys.stderr.flush()
    os._exit(code)


def serve(argv: Sequence[str], result_fd: int, lock: Callable[[lockdown.Config], None]) -> int:
    try:
        config = parse_config(argv, result_fd)
        lock(config)
    except lockdown.LockdownError as e:
        write_all(result_fd, sandbox_protocol.encode_frame({"status": "unavailable", "step": e.step, "reason": e.reason}))
        return sandbox_protocol.UNAVAILABLE_EXIT
    header, files = handle(config.job_dir)
    write_all(result_fd, sandbox_protocol.encode_frame(header, files))
    return 0


NUMBERS = ("--parent", "--cpu", "--memory", "--file-size", "--open-files")
"""The worker's integer options (no argparse: it costs a job about 8 ms to import)."""


def parse_config(argv: Sequence[str], result_fd: int) -> lockdown.Config:
    """The lockdown config from "--name value" pairs: --job-dir, the NUMBERS, and --fail-at (tests)."""
    try:
        options = dict(zip(argv[::2], argv[1::2], strict=True))
        parent, cpu, memory, file_size, open_files = (int(options[name]) for name in NUMBERS)
    except (ValueError, KeyError) as e:
        raise lockdown.LockdownError("arguments", f"bad worker arguments ({type(e).__name__}: {e})") from None
    job_dir, fail_at = options.get("--job-dir", ""), options.get("--fail-at", "")
    return lockdown.Config(job_dir, parent, result_fd, cpu, memory, file_size, open_files, fail_at)


def handle(job_dir: str) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Run the job in job_dir and return the result frame's header and files."""
    try:
        name, params, names = sandbox_protocol.decode_request(read(job_dir, REQUEST_FILE))
        converter = resolve(name)
        inputs = {n: read(os.path.join(job_dir, INPUT_DIR), n) for n in names}
        return success(converter(inputs, params))
    except BaseException as e:
        return failure(e), {}


def read(directory: str, name: str) -> bytes:
    with open(os.path.join(directory, name), "rb") as f:
        return f.read()


def resolve(name: str) -> Callable[[Mapping[str, bytes], Mapping[str, Any]], Converted]:
    """The function a converter name names. Imports its module (after the lockdown)."""
    try:
        module_name, function_name = sandbox_protocol.split_converter(name)
    except ValueError as e:
        raise UnknownConverter(str(e)) from None
    module = load_module(f"{PACKAGE}.{module_name}")
    function = getattr(module, function_name, None)
    if not isinstance(function, FunctionType) or function.__module__ != module.__name__ or function_name.startswith("_"):
        raise UnknownConverter(f"{name!r} is not a public function defined in {module.__name__}")
    return function


def load_module(path: str) -> Any:
    try:
        return importlib.import_module(path)
    except ModuleNotFoundError as e:
        if e.name != path:
            raise
        raise UnknownConverter(f"there is no module {path}") from None


def success(result: object) -> tuple[dict[str, Any], dict[str, bytes]]:
    if not isinstance(result, Converted):
        raise BadResult(f"the converter returned {type(result).__name__}, not Converted")
    files = dict(result.files)
    bad = [n for n, data in files.items() if not sandbox_protocol.is_plain_name(n) or not isinstance(data, bytes)]
    if bad:
        raise BadResult("Converted.files needs plain names and bytes values")
    try:
        json.dumps(result.data)
    except (TypeError, ValueError) as e:
        raise BadResult(f"Converted.data is not JSON-serialisable ({type(e).__name__})") from None
    return {"status": "ok", "data": result.data}, files


def failure(error: BaseException) -> dict[str, Any]:
    if isinstance(error, ConversionError):
        return {"status": "conversion_error", "message": str(error)[: sandbox_protocol.MAX_MESSAGE]}
    if isinstance(error, UnknownConverter):
        return {"status": "bad_converter", "message": str(error)[: sandbox_protocol.MAX_MESSAGE]}
    if isinstance(error, MemoryError):
        return {"status": "memory"}
    if isinstance(error, OSError) and error.errno == errno.EFBIG:
        return {"status": "file_size"}
    return {"status": "converter_failed", "error": error_type(error), "frames": frames(error)}


def error_type(error: BaseException) -> str:
    """The exception's type, plus the errno name of an OSError: never its message, which can quote the
    document."""
    kind = type(error)
    name = kind.__qualname__ if kind.__module__ == "builtins" else f"{kind.__module__}.{kind.__qualname__}"
    code = errno.errorcode.get(error.errno or 0) if isinstance(error, OSError) else None
    return f"{name} [{code}]" if code else name


def frames(error: BaseException) -> list[str]:
    """file:line in function, innermost last, for the hub's log. Source lines are code, not data."""
    summary = traceback.extract_tb(error.__traceback__)[-sandbox_protocol.MAX_FRAMES :]
    return [f"{f.filename}:{f.lineno} in {f.name}" for f in summary]


def write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


if __name__ == "__main__":
    main()
