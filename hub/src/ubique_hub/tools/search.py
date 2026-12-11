"""Search tools: start_search, get_more_search_results, stop_search, list_searches.

Searches run on the device through ripgrep (the agent's /v1/search endpoints). Claude addresses them by
sessionId; the hub's handle map records the device that owns each one, so get_more_search_results and
stop_search are hub tools that route by that map when deviceId is omitted (see proc_route).

start_search waits timeout_ms for the search to finish (3000 ms when omitted, as in Desktop Commander;
larger values are honoured up to the call's wall-time budget) and returns the first page of results.
The search itself may run on in the background for at least 30 seconds, and longer when the wait asked
for was longer.

The agent counts result lines; matches are counted here (see tally_of) so replies can name them apart
from context lines.

The agent's search replies carry no boot ID, so start_search asks the device's health for the current
one right after the search starts (an earlier poll's value may predate a restart).
"""

from ubique_hub.agent_client import AgentClient
from ubique_hub.errors import HubError
from ubique_hub.proc_handles import Handles
from ubique_hub.proc_route import positive_or, search_call, search_target, store_of, wait_ms, whole_number
from ubique_hub.search_format import (
    Snapshot,
    Tally,
    agent_options,
    count_matches,
    known_tally,
    render_list,
    render_page,
    render_start,
    render_stop,
    tally_from_page,
)
from ubique_hub.tools import ToolCall, tool

SEARCH_LIFETIME_MS = 30_000
"""The shortest time a search may run on the device (the agent's own default)."""

PAGE_LENGTH = 100


HEALTH_TIMEOUT_S = 5.0


async def read_all(call: ToolCall, client: AgentClient, snap: Snapshot) -> Snapshot:
    """Every result line of the search. A search that finished with more lines while it was being read
    is read once more: after it is done its results no longer change."""
    async def read(length: int) -> Snapshot:
        reply = await client.search_results(call.budget, sessionId=snap.session_id, offset=0, length=length)
        return Snapshot.from_reply(client.device.id, reply)

    full = await read(snap.total)
    if full.done and len(full.results) < full.total:
        full = await read(full.total)
    return full


async def tally_of(call: ToolCall, client: AgentClient, store: Handles, snap: Snapshot) -> Tally:
    """Matches and lines of a whole search: from this snapshot or the store when they settle it, else by
    reading every line. The count of a finished search is kept, and only when the read covered its
    whole final range, so it is read once and never from a slice."""
    tally = tally_from_page(snap) or known_tally(snap, await store.search_tally(snap.session_id))
    if tally is not None:
        return tally
    full = await read_all(call, client, snap)
    whole = tally_from_page(full)
    if whole is not None and full.done:
        await store.set_search_matches(snap.session_id, whole.matches)
    return whole or Tally(count_matches(full.results), full.total)


async def current_boot(call: ToolCall) -> str:
    """The device's boot ID now, or "" when its health does not answer (then a missing search is never
    reported as ended by a restart)."""
    try:
        health = await call.client.health(timeout_s=HEALTH_TIMEOUT_S)
    except HubError:
        return ""
    return str(health.get("bootId") or "")


@tool("start_search")
async def start_search(call: ToolCall) -> str:
    options = agent_options(call.arguments)
    wait = wait_ms(call)
    reply = await call.client.search_start(
        call.budget, **options, wait_ms=wait, timeout_ms=max(wait, SEARCH_LIFETIME_MS)
    )
    snap = Snapshot.from_reply(call.device.id, reply)
    store = store_of(call)
    context = options["searchType"] == "content" and options["contextLines"] > 0
    await store.add_search(call.device.id, snap.session_id, await current_boot(call), context=context)
    tally = await tally_of(call, call.client, store, snap)
    return render_start(call.device.id, snap, tally, call.budget.response_chars)


@tool("get_more_search_results", on_device=False)
async def get_more_search_results(call: ToolCall) -> str:
    session_id = call.arguments["sessionId"]
    offset = whole_number("offset", call.arguments.get("offset", 0))
    length = positive_or("length", call.arguments.get("length"), PAGE_LENGTH)
    store = store_of(call)
    target = await search_target(call, store, session_id)
    reply = await search_call(
        call, store, target, session_id, target.client.search_results, offset=offset, length=length
    )
    snap = Snapshot.from_reply(target.device.id, reply)
    tally = await tally_of(call, target.client, store, snap)
    return render_page(snap, tally, offset, call.budget.response_chars)


@tool("stop_search", on_device=False)
async def stop_search(call: ToolCall) -> str:
    session_id = call.arguments["sessionId"]
    store = store_of(call)
    target = await search_target(call, store, session_id)
    reply = await search_call(call, store, target, session_id, target.client.search_stop)
    snap = Snapshot.from_reply(target.device.id, reply)
    return render_stop(snap, await tally_of(call, target.client, store, snap))


@tool("list_searches")
async def list_searches(call: ToolCall) -> str:
    reply = await call.client.search_list(call.budget)
    snaps = [Snapshot.from_reply(call.device.id, s) for s in reply.get("sessions") or []]
    store = store_of(call)
    listed = {s.session_id for s in snaps}
    for handle in await store.device_searches(call.device.id):
        if handle.session_id not in listed:
            await store.forget_search(handle.session_id)
    rows = [(snap, await tally_of(call, call.client, store, snap)) for snap in snaps]
    return render_list(call.device.id, rows)
