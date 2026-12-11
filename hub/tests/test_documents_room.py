"""The room the hub keeps for document bytes (ubique_hub.documents.room): one fixed amount for all calls
together, taken before a document is moved and given back when the call ends, however it ends.

Most tests go through MCP against the real temporary agent and the real sandbox. They shrink the room to a
few documents (monkeypatched ROOM) and, where the scenario needs it, hold both job slots
(sandbox.SLOTS) so document calls wait, holding their bytes, as they would behind two long conversions.
"""

import asyncio
import collections
import contextlib
import time

import pytest

from conftest import fixture_bytes, probe_tool, put_fixture, serve_routes
from ubique_hub import pipeline
from ubique_hub.agent_client import AgentClient
from ubique_hub.documents import pdf_write_assets, room, sandbox, transfer
from ubique_hub.documents.room import NoRoom, Room
from ubique_hub.errors import AgentInternalError
from ubique_hub.files_common import FileToolError

BUSY = "The hub is busy with other documents and has no room right now for"
PNG = "images/testcard.png"
PNG_SIZE = len(fixture_bytes(PNG))


@pytest.fixture
def small_room(monkeypatch):
    """Shrinks the hub's room: small_room(n) makes it n bytes and returns it."""

    def make(capacity: int) -> Room:
        shrunk = Room(capacity)
        monkeypatch.setattr(room, "ROOM", shrunk)
        return shrunk

    return make


@pytest.fixture
def byte_reads(monkeypatch):
    """The paths the hub asks an agent's /v1/fs/read_bytes for, in order."""
    paths: list[str] = []
    original = AgentClient.fs_read_bytes

    async def recording(self, budget, **body):
        paths.append(body["path"])
        return await original(self, budget, **body)

    monkeypatch.setattr(AgentClient, "fs_read_bytes", recording)
    return paths


async def until(predicate, timeout_s: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting"
        await asyncio.sleep(0.02)


@contextlib.asynccontextmanager
async def both_slots_held():
    """Both job slots taken, as by two long conversions; given back on the way out."""
    taken = [sandbox.SLOTS.try_take() for _ in range(sandbox.LIMITS.max_jobs)]
    try:
        assert all(taken), "a job slot was already in use"
        yield
    finally:
        for got in taken:
            if got:
                sandbox.SLOTS.give_back()


@contextlib.asynccontextmanager
async def room_used_up(hub, workspace, shrunk: Room):
    """Both slots held and the room filled by two image reads waiting for a slot; on the way out the slots
    come free, the waiting reads finish (yielded list, filled then) and must give all their room back."""
    paths = [put_fixture(workspace, PNG, f"waiting-{i}.png") for i in range(2)]
    finished: list = []
    async with both_slots_held():
        waiting = [asyncio.create_task(hub.acall("read_file", path=str(p))) for p in paths]
        await until(lambda: shrunk.in_use == shrunk.capacity)
        yield finished
    finished.extend(await asyncio.gather(*waiting))
    assert [reply.is_error for reply in finished] == [False, False], [reply.text for reply in finished]
    assert all(reply.images for reply in finished)
    assert shrunk.in_use == 0


# --- the bound under load, through MCP -------------------------------------------------------------


def test_a_document_call_finding_no_room_is_refused_before_any_byte_is_read(make_hub, real_agent, workspace, small_room, byte_reads):
    shrunk = small_room(2 * PNG_SIZE)
    third = put_fixture(workspace, PNG, "third.png")
    hub = make_hub(real_agent)

    async def scenario():
        async with room_used_up(hub, workspace, shrunk) as finished:
            refused = await hub.acall("read_file", path=str(third))
        return refused, finished

    refused, finished = asyncio.run(scenario())
    assert refused.is_error
    assert refused.text == (
        f"{BUSY} {third} on device test ({PNG_SIZE:,} bytes), so it read nothing. Try again in a moment."
    )
    assert str(third) not in byte_reads
    assert len(finished) == 2


def test_text_reads_and_other_tools_still_answer_when_the_room_is_used_up(make_hub, real_agent, workspace, small_room):
    shrunk = small_room(2 * PNG_SIZE)
    (workspace / "notes.txt").write_text("plain text\n")
    hub = make_hub(real_agent)
    routes = {"/page": (200, "text/plain", b"a text page\n")}

    async def scenario():
        async with room_used_up(hub, workspace, shrunk):
            with serve_routes(routes) as base:
                return await asyncio.gather(
                    hub.acall("read_file", path=str(workspace / "notes.txt")),
                    hub.acall("read_file", path=f"{base}/page", isUrl=True),
                    hub.acall("list_directory", path=str(workspace)),
                    hub.acall("get_file_info", path=str(workspace / "notes.txt")),
                )

    text, page, listing, info = asyncio.run(scenario())
    assert not text.is_error and "plain text" in text.text
    assert not page.is_error and "a text page" in page.text
    assert not listing.is_error and "notes.txt" in listing.text
    assert not info.is_error and "size: 11" in info.text


def test_read_multiple_files_shares_the_room_and_shows_its_text_files(make_hub, real_agent, workspace, small_room, byte_reads):
    shrunk = small_room(2 * PNG_SIZE)
    picture = put_fixture(workspace, PNG, "picture.png")
    (workspace / "notes.txt").write_text("plain text\n")
    hub = make_hub(real_agent)

    async def scenario():
        async with room_used_up(hub, workspace, shrunk):
            return await hub.acall("read_multiple_files", paths=[str(picture), str(workspace / "notes.txt")])

    reply = asyncio.run(scenario())
    assert not reply.is_error
    assert f"{BUSY} {picture} on device test" in reply.text
    assert "plain text" in reply.text
    assert str(picture) not in byte_reads


def test_read_multiple_files_gives_each_document_its_room_back_when_it_is_done(make_hub, real_agent, workspace, small_room):
    shrunk = small_room(2 * PNG_SIZE)
    paths = [str(put_fixture(workspace, PNG, f"{i}.png")) for i in range(5)]
    hub = make_hub(real_agent)
    reply = hub.call("read_multiple_files", paths=paths)
    assert not reply.is_error, reply.text
    assert BUSY not in reply.text
    assert len(reply.images) == 5
    assert shrunk.in_use == 0


def test_a_document_url_finding_no_room_is_not_fetched(make_hub, real_agent, workspace, small_room):
    shrunk = small_room(2 * PNG_SIZE)
    served = collections.Counter()
    hub = make_hub(real_agent)

    async def scenario():
        async with room_used_up(hub, workspace, shrunk):
            with serve_routes({"/pic.png": (200, "image/png", fixture_bytes(PNG))}, served) as base:
                return base, await hub.acall("read_file", path=f"{base}/pic.png", isUrl=True)

    base, reply = asyncio.run(scenario())
    assert reply.is_error
    assert reply.text.startswith(f"{BUSY} {base}/pic.png on device test (up to {transfer.MAX_DOCUMENT_BYTES:,} bytes)")
    assert served["/pic.png"] == 0


def test_a_fetched_document_keeps_room_for_its_size_only(make_hub, real_agent, small_room):
    shrunk = small_room(transfer.MAX_DOCUMENT_BYTES)
    seen: list[int] = []

    async def fetch_then_look(call):
        await transfer.fetch_document(call, call.arguments["path"], transfer.MAX_DOCUMENT_BYTES)
        seen.append(shrunk.in_use)
        return "fetched"

    hub = make_hub(real_agent, tools=probe_tool(fetch_then_look))
    with serve_routes({"/pic.png": (200, "image/png", fixture_bytes(PNG))}) as base:
        assert hub.call("get_file_info", path=f"{base}/pic.png").text == "fetched"
    assert seen == [PNG_SIZE]
    assert shrunk.in_use == 0


def test_a_converted_file_finding_no_room_is_not_written(make_hub, real_agent, workspace, small_room):
    shrunk = small_room(1000)
    target = workspace / "new.docx"
    hub = make_hub(real_agent)
    reply = hub.call("write_file", path=str(target), content="# Title\nA line.")
    assert reply.is_error
    assert reply.text.startswith(f"{BUSY} the new {target} on device test (")
    assert reply.text.endswith("bytes), so it wrote nothing. Try again in a moment.")
    assert not target.exists()
    assert shrunk.in_use == 0


# --- room comes back on every ending -------------------------------------------------------------------
# Each test leaves the room exactly one document large, so a call that kept its room would make the next
# one busy.


def test_room_comes_back_after_a_conversion_error(make_hub, real_agent, workspace, small_room):
    broken = workspace / "broken.png"
    broken.write_bytes(b"\x89PNG\r\n\x1a\n not really an image")
    shrunk = small_room(broken.stat().st_size)
    hub = make_hub(real_agent)
    for _ in range(2):
        reply = hub.call("read_file", path=str(broken))
        assert reply.is_error and reply.text.startswith(f"Cannot show {broken} on device test"), reply.text
    assert shrunk.in_use == 0


def test_room_comes_back_after_a_call_that_waited_for_a_slot_in_vain(make_hub, real_agent, workspace, small_room):
    shrunk = small_room(PNG_SIZE)
    picture = put_fixture(workspace, PNG)
    hub = make_hub(real_agent, wall_time_s=2.0)

    async def scenario():
        async with both_slots_held():
            busy = await hub.acall("read_file", path=str(picture))
        return busy, await hub.acall("read_file", path=str(picture))

    busy, shown = asyncio.run(scenario())
    assert busy.is_error and "busy converting other documents" in busy.text
    assert not shown.is_error and shown.images
    assert shrunk.in_use == 0


def test_room_comes_back_when_the_call_runs_out_of_time(make_hub, real_agent, workspace, small_room):
    shrunk = small_room(PNG_SIZE)
    picture = put_fixture(workspace, PNG)
    held: list[int] = []

    async def read_then_hang(call):
        await transfer.read_document(call, call.arguments["path"])
        held.append(shrunk.in_use)
        await asyncio.sleep(30)

    hub = make_hub(real_agent, tools=probe_tool(read_then_hang), wall_time_s=1.0)
    for _ in range(2):
        reply = hub.call("get_file_info", path=str(picture))
        assert reply.is_error and "wall-time budget" in reply.text
    assert held == [PNG_SIZE, PNG_SIZE]
    assert shrunk.in_use == 0


def test_room_comes_back_when_the_call_is_cancelled(make_hub, real_agent, workspace, small_room):
    shrunk = small_room(PNG_SIZE)
    picture = put_fixture(workspace, PNG)

    async def read_then_hang(call):
        await transfer.read_document(call, call.arguments["path"])
        await asyncio.sleep(30)

    tools = probe_tool(read_then_hang)
    hub = make_hub(real_agent, tools=tools)
    for _ in range(2):
        running = hub.submit(pipeline.run_tool(hub.context, tools["get_file_info"], {"path": str(picture)}))
        asyncio.run(until(lambda: shrunk.in_use == PNG_SIZE))
        running.cancel()
        asyncio.run(until(lambda: shrunk.in_use == 0))
    assert shrunk.in_use == 0


@pytest.fixture
def grows_after_its_stat(monkeypatch):
    """grows_after_its_stat(path): the file at path gets 1,000 bytes longer right after the hub's fs/stat of it,
    as if another program were writing it while the hub reads it."""
    growing: set[str] = set()
    original = AgentClient.fs_stat

    async def stat_then_grow(self, budget, **body):
        reply = await original(self, budget, **body)
        if body["path"] in growing:
            with open(body["path"], "ab") as file:
                file.write(b"\0" * 1000)
        return reply

    monkeypatch.setattr(AgentClient, "fs_stat", stat_then_grow)
    return lambda path: growing.add(str(path))


@pytest.fixture
def fetches(monkeypatch):
    """Each /v1/fetch as (last part of the URL, room in use as it starts); a URL ending in /broken.png fails
    as an agent that lost its connection would."""
    seen: list[tuple[str, int]] = []
    original = AgentClient.fetch

    async def recording(self, budget, **body):
        seen.append((body["url"].rsplit("/", 1)[-1], room.ROOM.in_use))
        if body["url"].endswith("/broken.png"):
            raise AgentInternalError("test", "connection reset")
        return await original(self, budget, **body)

    monkeypatch.setattr(AgentClient, "fetch", recording)
    return seen


def test_write_pdf_gives_back_the_room_of_images_it_throws_away(make_hub, real_agent, workspace, small_room, grows_after_its_stat, fetches):
    """Images whose bytes moved and were then thrown away (an error page, a fetch cut at its cap, a fetch that
    failed, a file that grew after its stat) hold no room afterwards: the room is one image cap and a little
    more, and the good image after them still gets the whole cap."""
    cap = pdf_write_assets.MAX_IMAGE_BYTES
    shrunk = small_room(cap + 256 * 1024)
    grown = put_fixture(workspace, PNG, "grown.png")
    grows_after_its_stat(grown)
    routes = {
        "/missing.png": (404, "text/html", b"<h1>Not found</h1>" * 100),
        "/huge.png": (200, "image/png", b"\x89PNG\r\n\x1a\n" + b"\0" * cap),
        "/good.png": (200, "image/png", fixture_bytes(PNG)),
    }
    target = workspace / "thrown-away.pdf"
    hub = make_hub(real_agent)
    with serve_routes(routes) as base:
        images = ["missing.png", "huge.png", "broken.png"]
        content = "\n\n".join([f"![{name}]({base}/{name})" for name in images] + ["![grown](grown.png)", f"![good]({base}/good.png)"])
        reply = hub.call("write_pdf", path=str(target), content=content)
    assert not reply.is_error, reply.text
    assert f"- {base}/missing.png: the device got HTTP 404 for it" in reply.text
    assert f"- {base}/huge.png: it is larger than the {cap:,} bytes left for images" in reply.text
    assert f"- {base}/broken.png: connection reset" in reply.text
    assert f"- grown.png: {grown} on device test changed while the hub was reading it." in reply.text
    assert "good.png" not in reply.text and BUSY not in reply.text
    assert fetches == [("missing.png", cap), ("huge.png", cap), ("broken.png", cap), ("good.png", cap)]
    assert shrunk.in_use == 0


def test_a_load_refused_or_failed_after_taking_room_gives_it_back(make_hub, real_agent, workspace, small_room, grows_after_its_stat, fetches):
    shrunk = small_room(transfer.MAX_DOCUMENT_BYTES)
    grown = put_fixture(workspace, PNG, "grown.png")
    grows_after_its_stat(grown)
    held: list[int] = []

    async def fail_then_look(call):
        for load in (transfer.read_document(call, str(grown)), transfer.fetch_document(call, "http://127.0.0.1:9/broken.png", 1000)):
            with contextlib.suppress(FileToolError, AgentInternalError):
                await load
            held.append(shrunk.in_use)
        return "done"

    hub = make_hub(real_agent, tools=probe_tool(fail_then_look))
    assert hub.call("get_file_info", path=str(grown)).text == "done"
    assert held == [0, 0]
    assert fetches == [("broken.png", 1000)]


# --- the room and its scopes, unit tests -----------------------------------------------------------------


def test_the_room_never_lends_more_than_it_has():
    shared = Room(10)
    assert shared.try_take(6) and not shared.try_take(5) and shared.try_take(4)
    assert shared.in_use == 10
    shared.give_back(10)
    assert shared.in_use == 0


def test_a_scope_gives_back_what_it_took_however_it_ends(small_room):
    shrunk = small_room(10)
    with room.scope():
        room.take(4, "no room")
        assert shrunk.in_use == 4
    assert shrunk.in_use == 0
    with pytest.raises(ValueError), room.scope():
        room.take(4, "no room")
        raise ValueError("the call failed")
    assert shrunk.in_use == 0


def test_a_scope_inside_a_scope_gives_back_only_its_own(small_room):
    shrunk = small_room(10)
    with room.scope():
        room.take(3, "no room")
        with room.scope():
            room.take(5, "no room")
            assert shrunk.in_use == 8
        assert shrunk.in_use == 3
    assert shrunk.in_use == 0


def test_taking_more_than_is_left_raises_no_room_with_the_message_and_takes_nothing(small_room):
    shrunk = small_room(10)
    with room.scope():
        room.take(8, "no room")
        with pytest.raises(NoRoom, match="^the hub is full$"):
            room.take(3, "the hub is full")
        assert shrunk.in_use == 8


def test_giving_back_part_keeps_the_rest_until_the_scope_ends(small_room):
    shrunk = small_room(10)
    with room.scope():
        room.take(8, "no room")
        room.give_back(5)
        assert shrunk.in_use == 3
        room.give_back(9)  # never more than the scope took
        assert shrunk.in_use == 0
    assert shrunk.in_use == 0


def test_moving_document_bytes_outside_any_scope_is_a_hub_bug():
    with pytest.raises(RuntimeError, match="outside a room scope"):
        room.take(1, "no room")


def test_no_room_is_a_file_tool_error_so_per_file_reports_list_it():
    from ubique_hub.files_common import FileToolError

    assert issubclass(NoRoom, FileToolError)


def test_the_room_holds_every_single_call_s_largest_need():
    from ubique_hub.documents import pdf_write, pdf_write_assets

    largest_call = pdf_write.MAX_PDF_BYTES + pdf_write_assets.MAX_TOTAL_BYTES + sandbox.LIMITS.output_bytes
    assert room.CAPACITY >= largest_call
