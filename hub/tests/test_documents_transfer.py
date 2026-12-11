"""Bytes to and from the agent (ubique_hub.documents.transfer), inside real tool calls against the real
temporary agent: each test serves a probe handler under get_file_info's name with make_hub."""

import base64
import hashlib

import pytest

from conftest import probe_tool
from ubique_hub.documents import transfer
from ubique_hub.documents.transfer import Document, parse_bytes_reply
from ubique_hub.errors import AgentProtocolError
from ubique_hub.files_common import FileToolError


async def read_probe(call):
    document = await transfer.read_document(call, call.arguments["path"])
    return f"{document.size} {document.sha256} {document.name}"


def test_read_document_returns_the_whole_file_and_its_sha256(make_hub, real_agent, workspace):
    path = workspace / "blob.bin"
    data = bytes(range(256)) * 1000
    path.write_bytes(data)
    hub = make_hub(real_agent, tools=probe_tool(read_probe))
    reply = hub.call("get_file_info", path=str(path))
    assert not reply.is_error, reply.text
    assert reply.text == f"{len(data)} {hashlib.sha256(data).hexdigest()} {path}"


def test_read_document_refuses_a_file_over_the_cap_without_reading_it(make_hub, real_agent, workspace):
    async def small_cap(call):
        await transfer.read_document(call, call.arguments["path"], max_bytes=1000)
        return "read"

    path = workspace / "big.bin"
    path.write_bytes(b"x" * 1001)
    hub = make_hub(real_agent, tools=probe_tool(small_cap))
    reply = hub.call("get_file_info", path=str(path))
    assert reply.is_error
    assert f"{path} on device test is 1,001 bytes" in reply.text
    assert "the hub converts documents of at most 1,000 bytes" in reply.text


def test_read_document_on_a_directory_is_a_clear_error(make_hub, real_agent, workspace):
    hub = make_hub(real_agent, tools=probe_tool(read_probe))
    reply = hub.call("get_file_info", path=str(workspace))
    assert reply.is_error
    assert f"{workspace} on device test is a directory, not a file" in reply.text


def test_read_document_on_a_missing_file_says_so(make_hub, real_agent, workspace):
    hub = make_hub(real_agent, tools=probe_tool(read_probe))
    reply = hub.call("get_file_info", path=str(workspace / "nope.pdf"))
    assert reply.is_error
    assert "no such file" in reply.text


def test_read_document_outside_the_allowed_directories_is_refused(make_hub, real_agent, tmp_path):
    outside = tmp_path / "secret.pdf"
    outside.write_bytes(b"%PDF secret")
    hub = make_hub(real_agent, tools=probe_tool(read_probe))
    reply = hub.call("get_file_info", path=str(outside))
    assert reply.is_error
    assert "outside the allowed directories" in reply.text
    assert "secret" not in reply.text.replace(str(outside), "")


def write_back_probe(change_between=None):
    """A handler that reads the file, lets change_between(path) run (another program), then writes new
    bytes back with ifMatch set to the hash it read."""

    async def handler(call):
        path = call.arguments["path"]
        document = await transfer.read_document(call, path)
        if change_between:
            change_between(path)
        reply = await transfer.write_document(call, path, document.data.upper(), if_match=document.sha256)
        return f"wrote {reply['size']} {reply['sha256']}"

    return handler


def test_write_document_replaces_the_file_it_read(make_hub, real_agent, workspace):
    path = workspace / "doc.bin"
    path.write_bytes(b"hello bytes\x00\xff")
    hub = make_hub(real_agent, tools=probe_tool(write_back_probe()))
    reply = hub.call("get_file_info", path=str(path))
    assert not reply.is_error, reply.text
    assert path.read_bytes() == b"HELLO BYTES\x00\xff"
    assert reply.text == f"wrote 13 {hashlib.sha256(b'HELLO BYTES\x00\xff').hexdigest()}"


def test_write_document_does_not_overwrite_a_change_made_in_between(make_hub, real_agent, workspace):
    path = workspace / "doc.bin"
    path.write_bytes(b"original")

    def other_program(p):
        with open(p, "wb") as f:
            f.write(b"someone else's edit")

    hub = make_hub(real_agent, tools=probe_tool(write_back_probe(other_program)))
    reply = hub.call("get_file_info", path=str(path))
    assert reply.is_error
    assert f"{path} on device test changed after the hub read it" in reply.text
    assert "did not overwrite it" in reply.text
    assert "Read it again" in reply.text
    assert path.read_bytes() == b"someone else's edit"


def test_write_document_creates_a_new_file_only_when_it_is_absent(make_hub, real_agent, workspace):
    async def create(call):
        await transfer.write_document(call, call.arguments["path"], b"new\x00bytes", if_match=transfer.IF_ABSENT)
        return "created"

    hub = make_hub(real_agent, tools=probe_tool(create))
    fresh, taken = workspace / "fresh.bin", workspace / "taken.bin"
    taken.write_bytes(b"already here")
    assert hub.call("get_file_info", path=str(fresh)).text == "created"
    assert fresh.read_bytes() == b"new\x00bytes"
    reply = hub.call("get_file_info", path=str(taken))
    assert reply.is_error
    assert f"{taken} on device test already exists, so the hub did not overwrite it" in reply.text
    assert taken.read_bytes() == b"already here"


# --- the reply check, unit tests -------------------------------------------------------------------


def reply_for(data: bytes, *, size: int | None = None, eof: bool = True, sha: str | None = None) -> dict:
    return {
        "data": base64.b64encode(data).decode(),
        "offset": 0,
        "size": len(data) if size is None else size,
        "eof": eof,
        "sha256": hashlib.sha256(data).hexdigest() if sha is None else sha,
    }


def test_parse_bytes_reply_accepts_a_consistent_reply():
    document = parse_bytes_reply("dev", "/a/x.pdf", reply_for(b"%PDF data"), max_bytes=100)
    assert document == Document("/a/x.pdf", b"%PDF data", hashlib.sha256(b"%PDF data").hexdigest())
    assert document.size == 9


def test_parse_bytes_reply_says_when_the_file_changed_while_it_was_read():
    with pytest.raises(FileToolError, match="changed while the hub was reading it"):
        parse_bytes_reply("dev", "/a/x.pdf", reply_for(b"data", sha="0" * 64), max_bytes=100)


def test_parse_bytes_reply_refuses_a_file_that_grew_past_the_cap():
    with pytest.raises(FileToolError, match="is 101 bytes"):
        parse_bytes_reply("dev", "/a/x.pdf", reply_for(b"x" * 100, size=101, eof=False), max_bytes=100)


def test_parse_bytes_reply_refuses_a_reply_that_makes_no_sense():
    with pytest.raises(AgentProtocolError):
        parse_bytes_reply("dev", "/a/x.pdf", {"data": "not base64!", "size": 3, "eof": True}, max_bytes=100)
    with pytest.raises(AgentProtocolError):
        parse_bytes_reply("dev", "/a/x.pdf", {"size": 3}, max_bytes=100)
