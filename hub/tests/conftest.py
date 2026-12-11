"""Shared fixtures: a real temporary ubique-agent and a running hub in front of it.

Tests call the hub the way Claude does, through MCP `tools/call` over Streamable HTTP:

    def test_something(hub, workspace):
        reply = hub.call("list_directory", path=str(workspace))
        assert not reply.is_error

Fixtures (see hub/README.md, "Writing a tool"):

- `real_agent` (session): one agent on 127.0.0.1 with an ephemeral port. Its policy allows only its
  workspace directory. Device id "test".
- `workspace` (function): a fresh, empty directory inside the agent's workspace, for one test.
- `start_agent` (session): factory for more agents, `start_agent("second")`, stopped at session end.
  `start_agent("x", allowed_sources=["10.0.0.9"])` makes one that refuses requests from 127.0.0.1, where
  the hub in these tests connects from (every call gets 403 source_not_allowed).
  Every agent also gets SIGTERM (and stops its process sessions) when pytest dies without its teardown,
  e.g. killed by `timeout` (`die_with_this_process`, tests/test_fixture_agents.py). Use
  `preexec_fn=die_with_this_process()` for any other long-lived process a test starts.
- `hub` (session): a hub serving `real_agent` only. Shared by many tests: do not change its state.
- `make_hub` (function): factory for a hub with chosen devices and settings, stopped after the test:
  `make_hub(real_agent, offline_device("mac1"), poll_interval_s=1)`. Devices are AgentHandles or
  devices.yaml entries (`real_agent.device_entry(name="x")`); `tools={name: ToolSpec}` replaces the
  registered tools.
- `offline_device(id)`: a devices.yaml entry for a device that refuses connections.

Hub replies are `Reply(text, is_error, content)`; `reply.json()` parses the text and `reply.images`
gives each image block as `(mime_type, bytes)`.

Helpers for document tests (see hub/README.md, "Writing a document format"):

- `fixture_bytes("images/testcard.png")` and `put_fixture(workspace, "images/testcard.png", "pic.png")`:
  the files in tests/fixtures/<format>/, read or copied into the agent's workspace.
- `probe_tool(handler, name="get_file_info")`: a `tools=` mapping for make_hub that serves `handler` under
  a reference tool's name, so a test can run hub-side code (transfer.read_document, write_document, a
  format handler) inside a real tool call against the real agent.
- `serve_routes({"/path": (status, content_type, body)})`: a context manager running a small HTTP server
  on 127.0.0.1 (an ephemeral port) for isUrl reads; it yields the base URL. A route given as a list of
  answers gives them in turn (the last one repeats), and `served` (a Counter) counts the requests per path.
- `png_bytes(width, height, noise=..., alpha=..., declared=...)`: a PNG written without any image library.

Several agents run this suite at the same time in the same tree: everything here uses temporary
directories and ephemeral ports, never fixed ones.
"""

import asyncio
import base64
import collections
import concurrent.futures
import contextlib
import ctypes
import json
import os
import re
import secrets
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import httpx2
import mcp
import pytest
import uvicorn
import yaml
from mcp.client.streamable_http import streamable_http_client

from ubique_hub.config import load_settings
from ubique_hub.server import create_app
from ubique_hub.tools import ToolSpec, reference_tools

REPO = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
AGENT_DIR = REPO / "agent"
EXAMPLE_POLICY = json.loads((AGENT_DIR / "deploy" / "policy.example.json").read_text())
GO_PATH = "/usr/local/go/bin"
STARTUP_TIMEOUT_S = 30.0
_LISTENING = re.compile(rb"serving (\S+) as ")


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    return "asyncio"


# --- the agent -----------------------------------------------------------------------------------


def _newest_agent_source() -> float:
    files = [*AGENT_DIR.rglob("*.go"), AGENT_DIR / "go.mod", AGENT_DIR / "go.sum"]
    return max(f.stat().st_mtime for f in files if f.exists())


@pytest.fixture(scope="session")
def agent_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """$UBIQUE_TEST_AGENT when set (to test against a given agent build, such as the installed
    version); else agent/bin/ubique-agent when it is newer than every agent source file; else a fresh
    build of agent/."""
    chosen = os.environ.get("UBIQUE_TEST_AGENT")
    if chosen:
        return Path(chosen)
    prebuilt = AGENT_DIR / "bin" / "ubique-agent"
    if prebuilt.exists() and prebuilt.stat().st_mtime >= _newest_agent_source():
        return prebuilt
    out = tmp_path_factory.mktemp("agent-bin") / "ubique-agent"
    env = {**os.environ, "PATH": f"{GO_PATH}:{os.environ.get('PATH', '')}", "GOTOOLCHAIN": "local"}
    build = subprocess.run(
        ["go", "build", "-o", str(out), "./cmd/ubique-agent"], cwd=AGENT_DIR, env=env, capture_output=True, text=True
    )
    if build.returncode != 0:
        pytest.fail(f"go build of ubique-agent failed:\n{build.stderr}")
    return out


@dataclass
class AgentHandle:
    """A running temporary agent. `workspace` is the only directory its policy allows."""

    device_id: str
    host: str
    port: int
    workspace: Path
    token_file: Path
    state_dir: Path
    log_file: Path
    process: subprocess.Popen

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def device_entry(self, **fields: Any) -> dict[str, Any]:
        """This agent as a devices.yaml entry for make_hub. "_token_file" tells make_hub which token
        to copy into the hub's credentials as `credential`; make_hub removes it from the file."""
        entry = {
            "id": self.device_id,
            "name": f"{self.device_id} (test agent)",
            "os": "linux",
            "address": self.host,
            "port": self.port,
            "credential": f"{self.device_id}.token",
            "_token_file": self.token_file,
        }
        return entry | fields

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


def _write_private(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o600)


DEFAULT_SOURCES = ("127.0.0.1",)


def _agent_files(
    root: Path, device_id: str, allowed_sources: Sequence[str] = DEFAULT_SOURCES
) -> tuple[Path, Path, Path, Path]:
    workspace, state = root / "workspace", root / "state"
    workspace.mkdir()
    state.mkdir()
    token_file = root / "token"
    _write_private(token_file, secrets.token_hex(32) + "\n")
    policy = {
        "allowedDirectories": [str(workspace)],
        "blockedCommands": EXAMPLE_POLICY["blockedCommands"],
        "protectedPaths": [],
    }
    (root / "policy.json").write_text(json.dumps(policy))
    config = {
        "device_id": device_id,
        "listen": "127.0.0.1:0",
        "allowed_sources": list(allowed_sources),
        "token_file": str(token_file),
        "policy_file": str(root / "policy.json"),
        "state_dir": str(state),
        "shell": "/bin/bash",
    }
    (root / "config.json").write_text(json.dumps(config))
    return workspace, state, token_file, root / "config.json"


def _wait_for_address(log_file: Path, process: subprocess.Popen) -> str:
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    while time.monotonic() < deadline:
        found = _LISTENING.search(log_file.read_bytes())
        if found:
            return found.group(1).decode()
        if process.poll() is not None:
            break
        time.sleep(0.02)
    process.kill()
    pytest.fail(f"ubique-agent did not start:\n{log_file.read_text()}")


def _wait_for_health(handle: AgentHandle, ready: Sequence[int] = (200,)) -> None:
    headers = {"Authorization": "Bearer " + handle.token_file.read_text().strip()}
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            if httpx.get(handle.url + "/v1/health", headers=headers, timeout=2).status_code in ready:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.05)
    handle.stop()
    pytest.fail(f"ubique-agent never answered /v1/health:\n{handle.log_file.read_text()}")


PR_SET_PDEATHSIG = 1


def die_with_this_process(sig: int = signal.SIGTERM) -> Callable[[], None] | None:
    """A preexec_fn for Popen: the child gets sig when this process dies, however it dies (a killed
    pytest runs no teardown). Linux only (None elsewhere, i.e. no preexec_fn).

    The kernel sends the signal when the thread that started the child ends, so start the child from
    pytest's main thread, as fixtures and tests do. The setting survives exec; it is checked again after
    it is set, in case this process died between the fork and the prctl."""
    if sys.platform != "linux":
        return None
    prctl = ctypes.CDLL(None, use_errno=True).prctl
    prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    prctl.restype = ctypes.c_int
    parent = os.getpid()

    def set_parent_death_signal() -> None:
        if prctl(PR_SET_PDEATHSIG, int(sig), 0, 0, 0) != 0 or os.getppid() != parent:
            os._exit(1)

    return set_parent_death_signal


def launch_agent(
    binary: Path, root: Path, device_id: str, allowed_sources: Sequence[str] = DEFAULT_SOURCES
) -> AgentHandle:
    """An agent that gets SIGTERM, and so stops its sessions, when this process dies. When its
    allowed_sources leave out 127.0.0.1 it is ready once it answers 403, since the check comes from here."""
    workspace, state, token_file, config = _agent_files(root, device_id, allowed_sources)
    log_file = root / "agent.log"
    with log_file.open("wb") as log:
        process = subprocess.Popen(
            [str(binary), "serve", "--config", str(config)],
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            preexec_fn=die_with_this_process(),
        )
    host, port = _wait_for_address(log_file, process).rsplit(":", 1)
    handle = AgentHandle(device_id, host, int(port), workspace, token_file, state, log_file, process)
    _wait_for_health(handle, ready=(200,) if "127.0.0.1" in allowed_sources else (403,))
    return handle


@pytest.fixture(scope="session")
def start_agent(agent_binary: Path, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Callable[..., AgentHandle]]:
    handles: list[AgentHandle] = []

    def start(device_id: str = "test", allowed_sources: Sequence[str] = DEFAULT_SOURCES) -> AgentHandle:
        root = tmp_path_factory.mktemp(f"agent-{device_id}")
        handle = launch_agent(agent_binary, root, device_id, allowed_sources)
        handles.append(handle)
        return handle

    yield start
    for handle in handles:
        handle.stop()


@pytest.fixture(scope="session")
def real_agent(start_agent: Callable[..., AgentHandle]) -> AgentHandle:
    return start_agent("test")


@pytest.fixture
def workspace(real_agent: AgentHandle, request: pytest.FixtureRequest) -> Path:
    """A fresh directory inside real_agent's allowed workspace, for this test only."""
    name = re.sub(r"[^A-Za-z0-9_.-]+", "_", request.node.name)[:60]
    path = real_agent.workspace / f"{name}-{uuid.uuid4().hex[:8]}"
    path.mkdir()
    return path


def set_access_list(
    path: Path,
    users: Sequence[tuple[int, int]] = (),
    group: int = 0,
    groups: Sequence[tuple[int, int]] = (),
    mask: int = 4,
    other: int = 0,
) -> Path:
    """Gives path a POSIX access list (ACL), stored the way the kernel keeps one.

    The entries, in the kernel's order: the owner (read), each (uid, permissions) in users, the owning
    group, each (gid, permissions) in groups, the mask, then everyone else. Permissions are the usual
    bits (4 is read). `set_access_list(path, users=[(os.geteuid(), 4)])` makes the file systemd's
    LoadCredential= hands a service: stat reports it as mode 0440, because the group bits of a file with
    an access list hold the mask, not the group's access.
    """
    unnamed = 0xFFFFFFFF
    entries = [
        (0x01, 4, unnamed),
        *((0x02, permissions, uid) for uid, permissions in users),
        (0x04, group, unnamed),
        *((0x08, permissions, gid) for gid, permissions in groups),
        (0x10, mask, unnamed),
        (0x20, other, unnamed),
    ]
    packed = b"".join(struct.pack("<HHI", *entry) for entry in entries)
    os.setxattr(path, "system.posix_acl_access", struct.pack("<I", 2) + packed)
    return path


def closed_port() -> int:
    """A local port that nothing listens on (bound once, then released)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def offline_device() -> Callable[..., dict[str, Any]]:
    def entry(device_id: str = "offline", **fields: Any) -> dict[str, Any]:
        base = {"id": device_id, "address": "127.0.0.1", "port": closed_port(), "credential": f"{device_id}.token"}
        return base | fields

    return entry


# --- the hub -------------------------------------------------------------------------------------


@dataclass
class Reply:
    """A tools/call result: the text blocks joined by newlines, the error flag and all content."""

    text: str
    is_error: bool
    content: list[Any]

    def json(self) -> Any:
        return json.loads(self.text)

    @property
    def images(self) -> list[tuple[str, bytes]]:
        """Each image block as (mime_type, decoded bytes), in order."""
        return [
            (block.mime_type, base64.b64decode(block.data))
            for block in self.content
            if getattr(block, "type", None) == "image"
        ]


class HubHandle:
    """A hub running in a background thread on 127.0.0.1 with an ephemeral port.

    `call(tool, **arguments)` and `list_tools()` are synchronous and open a fresh MCP session each time
    (the hub is stateless). Inside an async test use `await acall(...)` / `await alist_tools()`.
    `context` is the hub's live HubContext (registry, settings, audit sink, runtime config).
    """

    def __init__(self, app: Any, settings: Any, secret: str, sock: socket.socket) -> None:
        self.settings = settings
        self.secret = secret
        self.context = app.state.hub
        self.url = f"http://127.0.0.1:{sock.getsockname()[1]}{settings.mcp_path}"
        self._sock = sock
        self._server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False, lifespan="on"))
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread = threading.Thread(target=self._run, name="ubique-hub-test", daemon=True)

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        try:
            self._loop.run_until_complete(self._server.serve(sockets=[self._sock]))
        finally:
            self._loop.close()

    def start(self) -> "HubHandle":
        self._thread.start()
        deadline = time.monotonic() + STARTUP_TIMEOUT_S
        while not self._server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:
                pytest.fail("the hub did not start; see the log output above")
            time.sleep(0.01)
        return self

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=15)
        self._sock.close()

    @property
    def headers(self) -> dict[str, str]:
        return {self.settings.secret_header: self.secret}

    @contextlib.asynccontextmanager
    async def client(self, *, mode: str = "auto", headers: dict[str, str] | None = None):
        """An MCP client session to this hub; headers replace the secret header when given."""
        async with httpx2.AsyncClient(headers=self.headers if headers is None else headers, timeout=120) as http:
            async with mcp.Client(streamable_http_client(self.url, http_client=http), mode=mode) as session:
                yield session

    async def acall(self, tool: str, /, **arguments: Any) -> Reply:
        async with self.client() as session:
            result = await session.call_tool(tool, arguments)
        texts = [block.text for block in result.content if getattr(block, "type", None) == "text"]
        return Reply("\n".join(texts), bool(result.is_error), list(result.content))

    def call(self, tool: str, /, **arguments: Any) -> Reply:
        return asyncio.run(self.acall(tool, **arguments))

    async def alist_tools(self) -> list[Any]:
        async with self.client() as session:
            return list((await session.list_tools()).tools)

    def list_tools(self) -> list[Any]:
        return asyncio.run(self.alist_tools())

    def submit(self, coroutine: Any) -> "concurrent.futures.Future[Any]":
        """Run coroutine inside the hub's event loop (as its MCP server runs a call); cancel the returned
        future to cancel it there."""
        assert self._loop is not None
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop)

    def poll_now(self) -> None:
        """Run one device poll inside the hub now (instead of waiting for the poll interval)."""
        assert self._loop is not None
        asyncio.run_coroutine_threadsafe(self.context.registry.poll_once(), self._loop).result(timeout=15)


def _hub_files(root: Path, devices: tuple[Any, ...]) -> tuple[Path, Path, str]:
    creds = root / "credentials"
    creds.mkdir(mode=0o700)
    entries = []
    for device in devices:
        entry = dict(device.device_entry() if isinstance(device, AgentHandle) else device)
        token_file = entry.pop("_token_file", None)
        token = Path(token_file).read_text() if token_file else secrets.token_hex(32)
        _write_private(creds / entry["credential"], token)
        entries.append(entry)
    secret = secrets.token_hex(32)
    _write_private(creds / "hub_secret", secret)
    devices_file = root / "devices.yaml"
    devices_file.write_text(yaml.safe_dump({"devices": entries}, sort_keys=False))
    return devices_file, creds, secret


def launch_hub(root: Path, devices: tuple[Any, ...], tools: Any = None, **overrides: Any) -> HubHandle:
    """Write a devices file and credentials for `devices` (AgentHandles or devices.yaml entries) under
    root, and start a hub for them. `tools` replaces the registered tools (a name -> ToolSpec mapping)."""
    devices_file, creds, secret = _hub_files(root, devices)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    paths = {"devices_file": str(devices_file), "credentials_dir": str(creds), "state_dir": str(root / "state")}
    settings = load_settings(None, env={}, overrides=paths | {"port": sock.getsockname()[1]} | overrides)
    app = create_app(settings, tools=tools)
    return HubHandle(app, settings, secret, sock).start()


@pytest.fixture(scope="session")
def hub(real_agent: AgentHandle, tmp_path_factory: pytest.TempPathFactory) -> Iterator[HubHandle]:
    """A hub serving real_agent only, shared by the whole session."""
    handle = launch_hub(tmp_path_factory.mktemp("hub"), (real_agent,))
    yield handle
    handle.stop()


@pytest.fixture
def make_hub(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Callable[..., HubHandle]]:
    """make_hub(*devices, tools=None, **settings): a hub for this test only, stopped afterwards."""
    handles: list[HubHandle] = []

    def make(*devices: Any, tools: Any = None, **overrides: Any) -> HubHandle:
        handle = launch_hub(tmp_path_factory.mktemp("hub"), devices, tools, **overrides)
        handles.append(handle)
        return handle

    yield make
    for handle in handles:
        handle.stop()


def probe_tool(handler: Callable[..., Any], name: str = "get_file_info", *, on_device: bool = True) -> dict[str, ToolSpec]:
    """make_hub(..., tools=probe_tool(handler)): a hub whose only tool is `handler`, served under the
    reference tool `name` (its schema applies to the arguments)."""
    reference = reference_tools()[name]
    return {name: ToolSpec(name, reference.description, reference.input_schema, handler, on_device)}


# --- document helpers ----------------------------------------------------------------------------


def fixture_bytes(relative: str) -> bytes:
    """The bytes of tests/fixtures/<relative>, e.g. "images/testcard.png"."""
    return (FIXTURES / relative).read_bytes()


def put_fixture(directory: Path, relative: str, name: str | None = None) -> Path:
    """Copy tests/fixtures/<relative> into directory (a workspace), as name when given; returns the path."""
    target = directory / (name or Path(relative).name)
    target.write_bytes(fixture_bytes(relative))
    return target


Answer = tuple[int, str, bytes]


def next_answer(route: Answer | Sequence[Answer], turn: int) -> Answer:
    """A route's answer to its request number turn (0-based): the tuple, or the list's turn-th entry, the
    last one repeating."""
    if isinstance(route, tuple):
        return route
    return route[min(turn, len(route) - 1)]


class _Routes(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 (http.server's name)
        route = self.server.routes.get(self.path, (404, "text/plain", b"no such page"))
        status, content_type, body = next_answer(route, self.server.served[self.path])
        self.server.served[self.path] += 1
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


@contextlib.contextmanager
def serve_routes(
    routes: Mapping[str, Answer | Sequence[Answer]], served: "collections.Counter[str] | None" = None
) -> Iterator[str]:
    """An HTTP server on 127.0.0.1 (ephemeral port) answering GET path with (status, content type, body)
    from routes, 404 otherwise; a list of answers is given in turn, the last one repeating. served, when
    given, counts the requests per path. Yields its base URL, e.g. "http://127.0.0.1:41234"."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Routes)
    server.routes = routes
    server.served = collections.Counter() if served is None else served
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def png_bytes(
    width: int, height: int, *, noise: bool = False, alpha: bool = False, declared: tuple[int, int] | None = None
) -> bytes:
    """A valid 8-bit PNG written without any image library: a flat colour, or random pixels (noise=True,
    which does not compress). alpha adds a half-transparent alpha channel. declared writes other
    dimensions into the header than the pixels sent (a decompression bomb's shape)."""
    channels = 4 if alpha else 3
    flat = b"\x00" + bytes([200, 60, 30, 128][:channels]) * width
    packer = zlib.compressobj(6)
    pixels = b"".join(packer.compress(b"\x00" + os.urandom(width * channels) if noise else flat) for _ in range(height))
    w, h = declared or (width, height)
    header = struct.pack(">IIBBBBB", w, h, 8, 6 if alpha else 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", pixels + packer.flush())
        + _png_chunk(b"IEND", b"")
    )
