"""The room the hub keeps for document bytes: one fixed amount, ROOM, shared by every call.

Documents are the large things the hub holds. A document is held from the moment it is read from a device
until the call that read it ends, and meanwhile it may wait for one of the sandbox's two job slots
(sandbox.py): without a bound, the bytes of every waiting call add up. So transfer.py takes room for a
document's bytes before it moves them:

- a file: its size (from fs/stat), before fs/read_bytes;
- a URL fetched for a document: the fetch's byte cap, before /v1/fetch, cut down to the body's size once it
  has arrived (a page fetched for text takes none until it turns out to be a document);
- a converted file written back: its size, before fs/write.

Room taken in a scope is given back when the scope ends, however it ends: success, error, timeout or
cancellation. The pipeline runs every tool call in a scope, and read_multiple_files each of its documents,
so a long list needs room for the two documents it converts at once, not for all of them. Moving document
bytes outside any scope is a hub bug (RuntimeError).

A call that finds no room is refused at once (NoRoom, a busy message), before it reads anything. It does not
wait for room: it may hold some already (write_pdf takes room for each source and image, a write for what
it read and then for what it writes back), and two calls each holding room while waiting for more would
block each other until their deadlines. A document that got room still queues for a job slot within its
call's time; the room is the bound on that queue, in bytes.

CAPACITY is 128 MiB. The largest single call (write_pdf modify: 32 MiB of PDFs, 24 MiB of images and up to
32 MiB written back) fits on an idle hub. A document crosses the agent's HTTP API as base64 inside JSON, so
the hub holds more than its bytes while it moves one (measured on a 16 MiB document: a read peaks at 4.1
times its size while its reply is parsed, then holds 1.0; a write holds 3.7 times while it is sent and
peaks at 5.3 while it is encoded; agent_client.py leaves nothing behind for the garbage collector). So the
hub's memory for documents stays under 3.7 x 128 MiB, plus one encoding at a time (1.7 x 32 MiB): about
525 MiB. With the hub at rest (under 100 MiB), two finishing jobs' results (2 x 32 MiB, decoded once more:
128 MiB) and two workers at the resident peaks measured for the document workers (under 200 MiB each), that is about
100 + 525 + 128 + 400 = 1153 MiB, inside the unit's MemoryMax (hub/deploy/ubique-hub.service). The hub
alone stays near half of it; a worker that grows past its share is the first to go when memory runs out
(lockdown.py sets its oom_score_adj to 1000), and the hub keeps running.
"""

import contextlib
import threading
from collections.abc import Iterator
from contextvars import ContextVar

from ubique_hub.files_common import FileToolError

MiB = 1 << 20
CAPACITY = 128 * MiB
"""Document bytes all calls together may hold (see the module docstring for the arithmetic)."""


class NoRoom(FileToolError):
    """The hub already holds as many document bytes as it allows; nothing was moved. A FileToolError, so
    read_multiple_files reports it in the file's own section and the other files are still shown."""


class Room:
    """A process-wide count of document bytes held, usable from any thread and event loop."""

    def __init__(self, capacity: int):
        self.capacity = capacity
        self._used = 0
        self._lock = threading.Lock()

    def try_take(self, size: int) -> bool:
        with self._lock:
            if self._used + size > self.capacity:
                return False
            self._used += size
            return True

    def give_back(self, size: int) -> None:
        with self._lock:
            self._used -= size

    @property
    def in_use(self) -> int:
        with self._lock:
            return self._used


ROOM = Room(CAPACITY)


class Holding:
    """The room one scope has taken from a Room."""

    def __init__(self, room: Room):
        self.room = room
        self.size = 0

    def take(self, size: int) -> bool:
        if not self.room.try_take(size):
            return False
        self.size += size
        return True

    def give_back(self, size: int) -> None:
        """Give back size bytes, never more than this scope holds."""
        size = min(size, self.size)
        self.size -= size
        self.room.give_back(size)


_HOLDING: ContextVar[Holding | None] = ContextVar("ubique_document_room", default=None)


@contextlib.contextmanager
def scope() -> Iterator[Holding]:
    """Run the body with room of its own: what it takes is given back when it ends, however it ends. Each
    asyncio task has its own scope, so tasks started inside one (read_multiple_files) open their own."""
    holding = Holding(ROOM)
    token = _HOLDING.set(holding)
    try:
        yield holding
    finally:
        _HOLDING.reset(token)
        holding.give_back(holding.size)


def current() -> Holding:
    holding = _HOLDING.get()
    if holding is None:
        raise RuntimeError("document bytes moved outside a room scope; the pipeline opens one for every call")
    return holding


def take(size: int, refusal: str) -> None:
    """Take size bytes of room for the current scope, or raise NoRoom(refusal) and take nothing."""
    if not current().take(size):
        raise NoRoom(refusal)


def give_back(size: int) -> None:
    """Give back part of the current scope's room early (a fetch that came back smaller than its cap)."""
    current().give_back(size)
