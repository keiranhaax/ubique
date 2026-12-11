"""Pure parts of the search tools: Desktop Commander's start_search arguments mapped to the agent's
search options, and what Claude reads back.

Results are one per line, as ripgrep prints them: a file name for file searches, `path:line: text`
for a match and `path-line- text` for a context line.

The agent counts result lines, and a content search with context lines returns several lines per match.
So every count Claude reads names matches and lines apart ("1 match (11 lines with context)"), and pages
of a search with context say how many of their lines are context. Paging offsets still count lines.
"""

import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ubique_hub.errors import AgentProtocolError
from ubique_hub.proc_handles import StoredTally
from ubique_hub.proc_route import whole_number

NOTE_ROOM = 600
"""Characters kept free for the legend and the notes around the results."""

HIDDEN_GLOB = "!.*"
"""Appended to filePattern when hidden files are not wanted: ripgrep's --glob lets hidden files and
directories through, and the last matching glob wins, so this one leaves them out again. The agent
splits filePattern at |, so the hub needs no new agent feature for it."""

LEGEND = "Context lines around a match are shown as path-line- text; matches as path:line: text."

PLURALS = {"result": "results", "match": "matches", "line": "lines", "context line": "context lines"}

MAX_RESULTS = 10_000
"""The largest maxResults the agent accepts; it lowers larger values to this."""

LEGACY_LIMIT_NOTE = "[The search stopped at maxResults.]"
"""start_search's note for a search at its limit when the agent does not report the limit (before 0.3.0)."""


@dataclass(frozen=True)
class Snapshot:
    """The agent's view of one search session plus one page of its results. Agents from 0.3.0 on also
    say why the search ended (end_reason: completed, limit, stopped, timeout or error) and its limit
    (max_results, and max_results_default when the caller gave none); older agents leave them out, and
    then the replies are what they were before."""

    session_id: str
    pattern: str
    search_type: str
    path: str
    done: bool
    error: str
    total: int
    limit_reached: bool
    runtime_ms: int
    offset: int
    results: tuple[Mapping[str, Any], ...]
    end_reason: str = ""
    max_results: int = 0
    max_results_default: bool = False

    @classmethod
    def from_reply(cls, device_id: str, reply: Mapping[str, Any]) -> "Snapshot":
        try:
            return cls(
                session_id=str(reply["sessionId"]),
                pattern=str(reply.get("pattern", "")),
                search_type=str(reply.get("searchType", "")),
                path=str(reply.get("path", "")),
                done=bool(reply.get("done")),
                error=str(reply.get("error") or ""),
                total=int(reply.get("totalResults", 0)),
                limit_reached=bool(reply.get("limitReached")),
                runtime_ms=int(reply.get("runtimeMs", 0)),
                offset=int(reply.get("offset", 0)),
                results=tuple(reply.get("results") or ()),
                end_reason=str(reply.get("endReason") or ""),
                max_results=int(reply.get("maxResults") or 0),
                max_results_default=bool(reply.get("maxResultsDefault")),
            )
        except (KeyError, TypeError, ValueError):
            raise AgentProtocolError(device_id, "the search reply is missing its sessionId") from None


@dataclass(frozen=True)
class Tally:
    """A search's match count and its line count (matches plus context lines)."""

    matches: int
    lines: int

    @property
    def context(self) -> bool:
        return self.lines != self.matches


def counted(n: int, unit: str) -> str:
    return f"{n} {unit if n == 1 else PLURALS[unit]}"


def count_matches(results: Sequence[Mapping[str, Any]]) -> int:
    return sum(1 for r in results if r.get("kind") == "match")


def tally_from_page(snap: Snapshot) -> Tally | None:
    """The tally when this snapshot alone settles it: a file search (every result is a match), or a page
    that holds every line of the search."""
    if snap.search_type == "files":
        return Tally(snap.total, snap.total)
    if snap.offset == 0 and len(snap.results) == snap.total:
        return Tally(count_matches(snap.results), snap.total)
    return None


def known_tally(snap: Snapshot, stored: StoredTally | None) -> Tally | None:
    """The tally from what the handle store knows: no context lines asked for, or a final count."""
    if stored is None:
        return None
    if not stored.context:
        return Tally(snap.total, snap.total)
    if stored.matches is not None:
        return Tally(stored.matches, snap.total)
    return None


def agent_options(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """The agent's search options for start_search's arguments, with Desktop Commander's defaults
    (searchType files, ignoreCase true, includeHidden false, contextLines 5, literalSearch false).
    timeout_ms is the wait, handled by the caller."""
    options: dict[str, Any] = {
        "path": arguments["path"],
        "pattern": arguments["pattern"],
        "searchType": arguments.get("searchType", "files"),
        "ignoreCase": arguments.get("ignoreCase", True),
        "includeHidden": arguments.get("includeHidden", False),
        "contextLines": max(0, whole_number("contextLines", arguments.get("contextLines", 5))),
        "literalSearch": arguments.get("literalSearch", False),
    }
    options.update({k: arguments[k] for k in ("filePattern", "earlyTermination") if k in arguments})
    file_pattern = str(arguments.get("filePattern") or "").strip()
    if not file_pattern:
        options.pop("filePattern", None)
    elif not options["includeHidden"]:
        options["filePattern"] = f"{file_pattern}|{HIDDEN_GLOB}"
    max_results = whole_number("maxResults", arguments.get("maxResults", 0))
    if max_results > 0:
        options["maxResults"] = max_results
    return options


def render_result(result: Mapping[str, Any]) -> str:
    kind = result.get("kind")
    if kind == "match":
        return f"{result.get('file')}:{result.get('line')}: {result.get('text', '')}"
    if kind == "context":
        return f"{result.get('file')}-{result.get('line')}- {result.get('text', '')}"
    return str(result.get("file"))


def limit_note(snap: Snapshot, legacy: str = "") -> str:
    """For a search that ended at its limit: the count is that limit, not the total, and how to get more.
    legacy when the agent does not report the limit; empty for a search that did not reach it."""
    if not snap.limit_reached:
        return ""
    if not snap.max_results:
        return legacy
    unit = "result" if snap.search_type == "files" else "match"
    limit = f"{snap.max_results:,} {unit if snap.max_results == 1 else PLURALS[unit]}"
    if snap.max_results_default:
        return (
            f"[The search stopped at the default limit of {limit}; there may be more. "
            f"Run start_search again with maxResults (up to {MAX_RESULTS:,}) for more.]"
        )
    if snap.max_results < MAX_RESULTS:
        return (
            f"[The search stopped at maxResults ({limit}); there may be more. "
            f"Run start_search again with a larger maxResults (up to {MAX_RESULTS:,}) for more.]"
        )
    return (
        f"[The search stopped at {limit}, the most one search returns; there may be more. "
        "Narrow the path, pattern or filePattern for the rest.]"
    )


def stopped(snap: Snapshot) -> bool:
    """stop_search ended the search before it finished, so its count is partial."""
    return snap.end_reason == "stopped"


def status_of(snap: Snapshot) -> str:
    if stopped(snap):
        return "STOPPED before it finished"
    if snap.error:
        return f"ERROR ({snap.error})"
    return "COMPLETED" if snap.done else "IN PROGRESS"


def unit_of(snap: Snapshot, tally: Tally) -> str:
    """What paging offsets count, in words: results (file names), matches, or lines (matches and context)."""
    if snap.search_type == "files":
        return "result"
    return "line" if tally.context else "match"


def qualifier(unit: str) -> str:
    return " (matches and context)" if unit == "line" else ""


def describe(snap: Snapshot, tally: Tally) -> str:
    """The search's size for Claude: "2 results", "30 matches" or "1 match (11 lines with context)"."""
    if snap.search_type == "files":
        return counted(tally.lines, "result")
    text = counted(tally.matches, "match")
    return f"{text} ({counted(tally.lines, 'line')} with context)" if tally.context else text


def count_of(snap: Snapshot, tally: Tally) -> str:
    """describe, marked partial for a search stop_search ended before it finished."""
    return f"partial count: {describe(snap, tally)}" if stopped(snap) else describe(snap, tally)


def summary(snap: Snapshot, tally: Tally) -> str:
    return f"{status_of(snap)}, {count_of(snap, tally)}, {snap.runtime_ms} ms"


def legend_for(results: Sequence[Mapping[str, Any]]) -> list[str]:
    return [LEGEND] if any(r.get("kind") == "context" for r in results) else []


def fit_results(lines: Sequence[str], room: int) -> list[str]:
    """The leading lines that fit in room characters (one newline each); a first line that does not
    fit is cut."""
    kept: list[str] = []
    used = 0
    for line in lines:
        used += len(line) + 1
        if used > room:
            break
        kept.append(line)
    if not kept and lines:
        return [lines[0][: max(room, 0)]]
    return kept


def more_note(snap: Snapshot, tally: Tally, shown: int) -> str:
    following = snap.offset + shown
    if following >= snap.total:
        return ""
    unit = unit_of(snap, tally)
    return (
        f"[Showing {PLURALS[unit]} {snap.offset}-{following - 1} of {snap.total}{qualifier(unit)}. Get more with "
        f'get_more_search_results(sessionId="{snap.session_id}", offset={following}).]'
    )


def running_note(snap: Snapshot) -> str:
    if snap.done:
        return ""
    return f'The search is still running: call get_more_search_results(sessionId="{snap.session_id}") for more.'


def long_result_note(snap: Snapshot, full: str, shown: str) -> str:
    """The first result was longer than the room and was cut: say so, and how to read that line, since
    get_more_search_results cannot return the rest of a result."""
    if full == shown:
        return ""
    result = snap.results[0]
    where = f"{result.get('file')} line {result.get('line')}" if result.get("line") else "a file path"
    note = (
        f"[Result {snap.offset} ({where}) has {len(full):,} characters; only the first {len(shown):,} fit in "
        "this response, and get_more_search_results cannot return the rest of a result."
    )
    if result.get("line"):
        command = f"sed -n '{result.get('line')}p' {shlex.quote(str(result.get('file')))} | fold -w 1000"
        note += f' Read the line on the device instead: start_process("{command}").'
    return note + "]"


def shown_results(snap: Snapshot, room: int) -> tuple[list[str], str]:
    """The result lines that fit in room, and the note for a first result that had to be cut."""
    rendered = [render_result(r) for r in snap.results]
    lines = fit_results(rendered, room)
    return lines, long_result_note(snap, rendered[0], lines[0]) if lines else ""


def render_start(device_id: str, snap: Snapshot, tally: Tally, room: int) -> str:
    head = [
        f'Started {snap.search_type} search session: {snap.session_id} on device "{device_id}"',
        f'Pattern: "{snap.pattern}"',
        f"Path: {snap.path}",
        f"Status: {summary(snap, tally)}",
    ]
    limit = limit_note(snap, LEGACY_LIMIT_NOTE)
    lines, long_note = shown_results(snap, room - sum(len(h) + 1 for h in head) - NOTE_ROOM - len(limit))
    if lines:
        body = ["Initial results:", *legend_for(snap.results[: len(lines)]), *lines]
    else:
        body = ["No matches." if snap.done else "No results yet."]
    notes = [
        long_note,
        more_note(snap, tally, len(lines)),
        limit,
        running_note(snap),
    ]
    return "\n".join(head + body + [n for n in notes if n])


def page_title(snap: Snapshot, tally: Tally, requested_offset: int, shown: Sequence[Mapping[str, Any]]) -> str:
    unit, n = unit_of(snap, tally), len(shown)
    if n == 0:
        return f"No {PLURALS[unit]} in this range ({describe(snap, tally)} in total)."
    first, last = snap.offset, snap.offset + n - 1
    if unit == "line":
        matches = count_matches(shown)
        split = f"{counted(matches, 'match')}, {counted(n - matches, 'context line')}"
        if requested_offset < 0:
            return f"Last {counted(n, 'line')} ({first}-{last} of {snap.total}; {split}):"
        return f"Lines {first}-{last} of {snap.total} ({split}):"
    if requested_offset < 0:
        return f"Last {counted(n, unit)} ({first}-{last} of {snap.total}):"
    return f"{PLURALS[unit].capitalize()} {first}-{last} of {snap.total}:"


def page_note(snap: Snapshot, tally: Tally, following: int) -> str:
    remaining = snap.total - following
    if remaining <= 0:
        return ""
    unit = unit_of(snap, tally)
    more = unit if remaining == 1 else PLURALS[unit]
    return (
        f"[{remaining} more {more}{qualifier(unit)}: "
        f'get_more_search_results(sessionId="{snap.session_id}", offset={following})]'
    )


def render_page(snap: Snapshot, tally: Tally, requested_offset: int, room: int) -> str:
    head = f'Search {snap.session_id} ({snap.search_type} "{snap.pattern}" in {snap.path}): {summary(snap, tally)}'
    limit = limit_note(snap)
    lines, long_note = shown_results(snap, room - len(head) - NOTE_ROOM - len(limit))
    shown = snap.results[: len(lines)]
    parts = [
        head,
        page_title(snap, tally, requested_offset, shown),
        *legend_for(shown),
        *lines,
        long_note,
        page_note(snap, tally, snap.offset + len(lines)),
        limit,
        running_note(snap),
    ]
    return "\n".join(p for p in parts if p)


def stop_head(snap: Snapshot, tally: Tally) -> str:
    """What stop_search did: ended the search, or found it already ended (said only by agents that
    report why a search ended)."""
    if stopped(snap):
        return f"Search {snap.session_id} was stopped before it finished; {count_of(snap, tally)}."
    if snap.end_reason:
        return f"Search {snap.session_id} had already ended before stop_search: {summary(snap, tally)}."
    return f"Search {snap.session_id} is stopped: {describe(snap, tally)}."


def render_stop(snap: Snapshot, tally: Tally) -> str:
    text = (
        f"{stop_head(snap, tally)} Read them with "
        f'get_more_search_results(sessionId="{snap.session_id}") until the device cleans the search up '
        "(30 minutes after it ends)."
    )
    return "\n".join(t for t in (text, limit_note(snap)) if t)


def list_line(snap: Snapshot, tally: Tally) -> str:
    """One search on one line, with the limit note at its end when the search stopped at its limit."""
    line = f'{snap.session_id}: {snap.search_type} search for "{snap.pattern}" in {snap.path}, {summary(snap, tally)}'
    note = limit_note(snap)
    return f"{line} {note}" if note else line


def render_list(device_id: str, rows: Sequence[tuple[Snapshot, Tally]]) -> str:
    if not rows:
        return f'No searches on device "{device_id}".'
    lines = [f'Searches on device "{device_id}":']
    lines.extend(list_line(s, t) for s, t in rows)
    return "\n".join(lines)
