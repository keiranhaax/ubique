"""The ubique-hub command: startup checks, --check (configuration and the document sandbox), and a real
foreground run that reports the sandbox once it serves."""

import asyncio
import contextlib
import functools
import logging
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
import yaml

from conftest import closed_port, die_with_this_process, set_access_list
from ubique_hub import cli
from ubique_hub.cli import main
from ubique_hub.documents import sandbox_check
from ubique_hub.documents.sandbox import run_sandboxed


def write_private(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o600)


@pytest.fixture
def setup(tmp_path, real_agent):
    creds = tmp_path / "creds"
    creds.mkdir()
    write_private(creds / "test.token", real_agent.token_file.read_text())
    secret = secrets.token_hex(32)
    write_private(creds / "hub_secret", secret)
    entry = {k: v for k, v in real_agent.device_entry().items() if k != "_token_file"}
    (tmp_path / "devices.yaml").write_text(yaml.safe_dump({"devices": [entry]}))
    args = ["--devices", str(tmp_path / "devices.yaml"), "--credentials-dir", str(creds)]
    return args + ["--state-dir", str(tmp_path / "state")], secret


def test_check_validates_everything_and_exits(setup, capsys):
    args, _ = setup
    assert main([*args, "--check"]) == 0
    out = capsys.readouterr().out
    assert out == "ubique-hub: configuration OK: 1 device (test); document sandbox OK (6 checks passed)\n"


@pytest.fixture
def broken_sandbox(monkeypatch):
    """Every job the sandbox check runs fails its landlock lockdown step, in the real worker."""
    monkeypatch.setattr(sandbox_check, "run_job", functools.partial(run_sandboxed, fail_at="landlock"))


def test_check_fails_when_the_document_sandbox_is_not_available(setup, broken_sandbox, capsys):
    args, _ = setup
    assert main([*args, "--check"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "ubique-hub: configuration OK: 1 device (test)\n"
    first = captured.err.splitlines()[0]
    assert first.startswith('ubique-hub: the document sandbox failed its check "a job runs": SandboxUnavailable:')
    assert "lockdown step landlock" in first
    assert captured.err.count("failed its check") == 6
    assert captured.err.endswith(
        "ubique-hub: the hub would start, but every document conversion would fail (files, search and "
        "processes would work).\n"
    )


def test_check_fails_when_the_sandbox_check_cannot_run(setup, monkeypatch, capsys):
    async def cannot_run(env):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(sandbox_check, "check", cannot_run)
    args, _ = setup
    assert main([*args, "--check"]) == 1
    assert 'failed its check "the sandbox check runs": OSError: [Errno 28] No space left on device' in (
        capsys.readouterr().err
    )


# --- the sandbox report at startup ------------------------------------------------------------------


@pytest.mark.anyio
async def test_the_startup_report_logs_one_line_when_the_sandbox_works(caplog):
    caplog.set_level(logging.INFO, logger="ubique_hub.cli")
    await cli.report_sandbox()
    lines = [r for r in caplog.records if r.name == "ubique_hub.cli"]
    assert len(lines) == 1
    assert lines[0].levelno == logging.INFO
    assert lines[0].getMessage().startswith("document sandbox available: 6 of 6 checks passed in ")


@pytest.mark.anyio
async def test_the_startup_report_warns_and_names_the_failed_step(broken_sandbox, caplog):
    caplog.set_level(logging.INFO, logger="ubique_hub.cli")
    await cli.report_sandbox()
    lines = [r for r in caplog.records if r.name == "ubique_hub.cli"]
    assert len(lines) == 1
    assert lines[0].levelno == logging.WARNING
    message = lines[0].getMessage()
    assert message.startswith('document sandbox not available: 6 of 6 checks failed, first "a job runs": ')
    assert "lockdown step landlock" in message
    assert message.endswith("Document conversions will fail; files, search and processes work.")


@pytest.mark.anyio
async def test_the_startup_report_warns_when_the_check_cannot_run(monkeypatch, caplog):
    async def cannot_run(env):
        raise RuntimeError("no event loop for you")

    monkeypatch.setattr(sandbox_check, "check", cannot_run)
    caplog.set_level(logging.INFO, logger="ubique_hub.cli")
    await cli.report_sandbox()
    (line,) = [r for r in caplog.records if r.name == "ubique_hub.cli"]
    assert line.levelno == logging.WARNING
    assert '"the sandbox check runs": RuntimeError: no event loop for you' in line.getMessage()


@pytest.mark.anyio
async def test_the_report_runs_after_startup_and_is_cancelled_at_shutdown(monkeypatch):
    events = []
    started = asyncio.Event()

    async def slow_report():
        events.append("report started")
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            events.append("report cancelled")
            raise

    @contextlib.asynccontextmanager
    async def lifespan(app):
        events.append("startup")
        yield
        events.append("shutdown")

    monkeypatch.setattr(cli, "report_sandbox", slow_report)
    async with cli.with_sandbox_report(lifespan)(object()):
        events.append("serving")
        await asyncio.wait_for(started.wait(), 5)
    assert events == ["startup", "serving", "report started", "report cancelled", "shutdown"]


def test_check_accepts_the_credentials_systemd_hands_a_service(setup, tmp_path, capsys):
    """Under LoadCredential= every credential is root's file with a read entry for the service's user
    in its access list, which stat reports as mode 0440."""
    args, _ = setup
    for name in ("hub_secret", "test.token"):
        set_access_list(tmp_path / "creds" / name, users=[(os.geteuid(), 4)])
    assert main([*args, "--check"]) == 0
    assert "configuration OK: 1 device (test)" in capsys.readouterr().out


def test_a_bad_config_file_stops_startup_with_its_message(tmp_path, capsys):
    (tmp_path / "hub.toml").write_text("port = 'x'\n")
    assert main(["--config", str(tmp_path / "hub.toml"), "--state-dir", "/x", "--credentials-dir", "/y"]) == 2
    assert "port must be an integer" in capsys.readouterr().err


def test_a_bad_devices_file_stops_startup(setup, tmp_path, capsys):
    args, _ = setup
    (tmp_path / "devices.yaml").write_text("devices: []\n")
    assert main([*args, "--check"]) == 2
    assert "no devices are listed" in capsys.readouterr().err


def test_a_missing_or_short_secret_stops_startup(setup, tmp_path, capsys):
    args, _ = setup
    write_private(tmp_path / "creds" / "hub_secret", "short")
    assert main([*args, "--check"]) == 2
    assert "shorter than 32 characters" in capsys.readouterr().err
    (tmp_path / "creds" / "hub_secret").unlink()
    assert main([*args, "--check"]) == 2
    assert "cannot read the hub secret" in capsys.readouterr().err


@pytest.mark.parametrize("mode", [0o644, 0o640])
def test_a_secret_its_group_or_other_users_can_read_stops_startup(setup, tmp_path, capsys, mode):
    args, _ = setup
    (tmp_path / "creds" / "hub_secret").chmod(mode)
    assert main([*args, "--check"]) == 2
    assert f"hub_secret has mode 0{mode:o}" in capsys.readouterr().err


def test_a_device_token_with_a_control_character_stops_startup_without_showing_it(setup, tmp_path, capsys):
    args, _ = setup
    token = "Ctl" * 11 + "\x1b[2J" + "Rest" * 8
    write_private(tmp_path / "creds" / "test.token", token + "\n")
    assert main([*args, "--check"]) == 2
    err = capsys.readouterr().err
    assert str(tmp_path / "creds" / "test.token") in err
    assert "cannot go in an HTTP header" in err
    assert "Ctl" not in err and "Rest" not in err and "\x1b" not in err


def test_a_hub_secret_with_a_space_stops_startup(setup, tmp_path, capsys):
    args, _ = setup
    write_private(tmp_path / "creds" / "hub_secret", "a" * 20 + " " + "b" * 20)
    assert main([*args, "--check"]) == 2
    err = capsys.readouterr().err
    assert "the hub secret" in err and "cannot go in an HTTP header" in err
    assert "a" * 20 not in err


def test_the_hub_runs_in_the_foreground_and_serves_mcp(setup):
    args, secret = setup
    port = closed_port()
    process = subprocess.Popen(
        [sys.executable, "-m", "ubique_hub", *args, "--port", str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        preexec_fn=die_with_this_process(),
    )
    try:
        url = f"http://127.0.0.1:{port}/mcp"
        assert wait_for(url) == 403
        params = {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}
        body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params}
        headers = {"X-Ubique-Hub-Secret": secret, "Accept": "application/json, text/event-stream"}
        reply = httpx.post(url, json=body, headers=headers, timeout=10)
        assert reply.json()["result"]["serverInfo"]["name"] == "ubique-hub"
    finally:
        process.terminate()
        output = process.communicate(timeout=15)[0].decode()
    assert secret not in output


def test_the_hub_reports_the_document_sandbox_after_it_starts_serving(setup, tmp_path):
    args, _ = setup
    port, log = closed_port(), tmp_path / "hub.log"
    with log.open("wb") as out:
        process = subprocess.Popen(
            [sys.executable, "-m", "ubique_hub", *args, "--port", str(port)],
            stdout=out,
            stderr=subprocess.STDOUT,
            preexec_fn=die_with_this_process(),
        )
    try:
        assert wait_for(f"http://127.0.0.1:{port}/mcp") == 403
        text = wait_for_line(log, "document sandbox")
    finally:
        process.terminate()
        process.wait(timeout=15)
    assert text.index("Application startup complete") < text.index("document sandbox available: 6 of 6 checks")
    assert "WARNING" not in text


def wait_for_line(log: Path, needle: str) -> str:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        text = log.read_text()
        if needle in text:
            return text
        time.sleep(0.1)
    pytest.fail(f"the hub never logged {needle!r}:\n{log.read_text()}")


def wait_for(url: str) -> int:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            return httpx.get(url, timeout=2).status_code
        except httpx.TransportError:
            time.sleep(0.1)
    pytest.fail("the hub did not start listening")
