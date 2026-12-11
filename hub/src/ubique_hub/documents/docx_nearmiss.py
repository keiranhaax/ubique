"""The near miss for edit_block on a DOCX: the closest text to an old_string that was not found exactly.

This is the agent's text-edit near miss (agent/internal/fsops/nearmiss.go) in Python, so a DOCX edit
reports a miss the way a text-file edit does: windows of lines around the size of old_string are ranked
by shared trigrams, the best CANDIDATES are compared by Levenshtein similarity (on at most MAX_RUNES
characters each), and the winner comes with a character diff (common_prefix{-removed-}{+added+}suffix).

Two parts are faster than a line-by-line port, with the same results (the tests check them against one):
each window's trigram set is built from a precomputed list of trigram ids, and Levenshtein uses
Hyyrö's bit-parallel form of Myers' algorithm on Python integers. Pure Python, no document library: it
runs inside the sandbox worker on text the converter made, and is unit-tested in-process.
"""

import heapq
import math
from collections import defaultdict
from dataclasses import dataclass

CANDIDATES = 8
"""Windows compared by edit distance after the trigram ranking (the agent's nearMissCandidates)."""
MAX_RUNES = 2000
"""Characters of each side the similarity looks at (the agent's levenshteinMaxRunes)."""
MAX_CHARS = 4 << 20
"""Largest text searched for a near miss. The agent stops at 1 MiB of a text file; a DOCX's pretty-printed
XML is several times its text, and this search takes a few seconds at 4 MiB in the worker."""


@dataclass(frozen=True)
class NearMiss:
    line: int
    """1-based line of the text where the closest window starts."""
    similarity: float
    """0 to 1, rounded to three decimals."""
    found: str
    diff: str


def find_near_miss(content: str, want: str, max_chars: int = MAX_CHARS) -> NearMiss | None:
    """The window of content most similar to want, or None when content is empty or over max_chars."""
    if not content or len(content) > max_chars:
        return None
    best, best_similarity = None, -1.0
    for line, text in candidates(content, want):
        found = similarity(want, text)
        if found > best_similarity:
            best_similarity = found
            best = NearMiss(line + 1, math.floor(found * 1000 + 0.5) / 1000, text, char_diff(want, text))
    return best


def split_after(content: str) -> list[str]:
    """Lines with their newline, as Go's strings.SplitAfter(content, "\n") (the last may be empty)."""
    parts = content.split("\n")
    return [part + "\n" for part in parts[:-1]] + [parts[-1]]


def candidates(content: str, want: str) -> list[tuple[int, str]]:
    """(0-based first line, text) of the CANDIDATES windows that share the most trigrams with want, in
    the agent's order: by score, then windows of fewer lines first, then earlier lines first."""
    lines = split_after(content)
    starts = line_starts(lines)
    ids, index = trigram_ids(content)
    wanted = {index[gram] for gram in trigrams(want) if gram in index}
    total_wanted = len(trigrams(want))
    keep_newline = want.endswith("\n")
    size = (want[:-1] if keep_newline else want).count("\n") + 1
    scored = []
    for order, (first, start, end) in enumerate(windows(content, starts, size, keep_newline)):
        got = set(ids[start : max(start, end - 2)])
        scored.append((overlap(len(got & wanted), total_wanted, len(got)), order, first, start, end))
    best = heapq.nsmallest(CANDIDATES, scored, key=lambda entry: (-entry[0], entry[1]))
    return [(first, content[start:end]) for _, _, first, start, end in best]


def line_starts(lines: list[str]) -> list[int]:
    """Offset of each line in the content, plus the content's length at the end."""
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line))
    return starts


def windows(content: str, starts: list[int], size: int, keep_newline: bool):
    """(first line, start offset, end offset) of every window of size-1 to size+1 lines (at least one),
    without its final newline unless want ends with one."""
    count = len(starts) - 1
    for width in range(max(1, size - 1), size + 2):
        for first in range(count - width + 1):
            start, end = starts[first], starts[first + width]
            if not keep_newline and end > start and content[end - 1] == "\n":
                end -= 1
            yield first, start, end


def trigram_ids(content: str) -> tuple[list[int], dict[str, int]]:
    """The id of the trigram at each position of content, and the id of each trigram."""
    index: defaultdict[str, int] = defaultdict()
    index.default_factory = index.__len__
    n = len(content) - 2
    grams = map(content.__getitem__, map(slice, range(n), range(3, n + 3)))
    return list(map(index.__getitem__, grams)), index


def trigrams(text: str) -> set[str]:
    return {text[i : i + 3] for i in range(len(text) - 2)}


def overlap(hits: int, wanted: int, got: int) -> float:
    """Shared trigrams over the larger of the two sets (0 when either is empty)."""
    if wanted == 0 or got == 0:
        return 0.0
    return hits / max(wanted, got)


def similarity(a: str, b: str) -> float:
    """1 - Levenshtein distance / the longer length, over the first MAX_RUNES characters of each."""
    a, b = a[:MAX_RUNES], b[:MAX_RUNES]
    longest = max(len(a), len(b))
    if longest == 0:
        return 1.0
    return 1 - levenshtein(a, b) / longest


def levenshtein(a: str, b: str) -> int:
    """Edit distance (insert, delete, substitute) between a and b: Hyyrö's bit-parallel algorithm, one
    bit per character of a."""
    if not a:
        return len(b)
    masks: dict[str, int] = {}
    for i, char in enumerate(a):
        masks[char] = masks.get(char, 0) | (1 << i)
    full, high = (1 << len(a)) - 1, 1 << (len(a) - 1)
    plus, minus, score = full, 0, len(a)
    for char in b:
        plus, minus, step = levenshtein_column(masks.get(char, 0), plus, minus, full, high)
        score += step
    return score


def levenshtein_column(match: int, plus: int, minus: int, full: int, high: int) -> tuple[int, int, int]:
    """One column of the bit-parallel table: the new vertical +1/-1 vectors and the score's change."""
    vertical = match | minus
    horizontal = (((match & plus) + plus) ^ plus) | match
    h_plus = minus | (~(horizontal | plus) & full)
    h_minus = plus & horizontal
    step = 1 if h_plus & high else -1 if h_minus & high else 0
    h_plus = ((h_plus << 1) | 1) & full
    h_minus = (h_minus << 1) & full
    return h_minus | (~(vertical | h_plus) & full), h_plus & vertical, step


def char_diff(expected: str, found: str) -> str:
    """found against expected: common prefix, {-only in expected-}, {+only in found+}, common suffix."""
    p = 0
    while p < len(expected) and p < len(found) and expected[p] == found[p]:
        p += 1
    s = 0
    while s < len(expected) - p and s < len(found) - p and expected[-1 - s] == found[-1 - s]:
        s += 1
    removed, added = expected[p : len(expected) - s], found[p : len(found) - s]
    parts = [expected[:p]]
    if removed:
        parts.append("{-" + removed + "-}")
    if added:
        parts.append("{+" + added + "+}")
    parts.append(expected[len(expected) - s :])
    return "".join(parts)
