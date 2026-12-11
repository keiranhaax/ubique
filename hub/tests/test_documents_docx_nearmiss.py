"""The DOCX near miss: the agent's text-edit near miss (agent/internal/fsops/nearmiss.go) in Python, for
edit_block on a DOCX's pretty-printed XML. Same windows, ranking, similarity, rounding and diff format, so
Claude sees the same kind of report for a DOCX as for a text file.

The module is pure Python and runs inside the sandbox worker; these tests call it in-process and check it
against a straight port of the Go code (textbook Levenshtein, one trigram set per window).
"""

import math
import random

import pytest

from ubique_hub.documents.docx_nearmiss import (
    MAX_CHARS,
    NearMiss,
    char_diff,
    find_near_miss,
    levenshtein,
    similarity,
)

# --- a straight port of the Go code, as the reference ---------------------------------------------------


def textbook_levenshtein(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
        prev = cur
    return prev[len(b)]


def trigrams(s: str) -> set[str]:
    return {s[i : i + 3] for i in range(len(s) - 2)}


def overlap(want: set[str], text: str) -> float:
    got = trigrams(text)
    if not want or not got:
        return 0.0
    return len(got & want) / max(len(want), len(got))


def go_split_after(content: str) -> list[str]:
    parts = content.split("\n")
    return [p + "\n" for p in parts[:-1]] + [parts[-1]]


def reference_near_miss(content: str, want: str) -> NearMiss | None:
    if not content:
        return None
    lines = go_split_after(content)
    grams = trigrams(want)
    size = (want[:-1] if want.endswith("\n") else want).count("\n") + 1
    windows = []
    for w in range(max(1, size - 1), size + 2):
        for i in range(0, len(lines) - w + 1):
            text = "".join(lines[i : i + w])
            if not want.endswith("\n") and text.endswith("\n"):
                text = text[:-1]
            windows.append((i, text, overlap(grams, text)))
    windows.sort(key=lambda c: -c[2])
    best, best_sim = None, -1.0
    for line, text, _ in windows[:8]:
        a, b = want[:2000], text[:2000]
        longest = max(len(a), len(b))
        sim = 1.0 if longest == 0 else 1 - textbook_levenshtein(a, b) / longest
        if sim > best_sim:
            best_sim = sim
            best = NearMiss(line + 1, math.floor(sim * 1000 + 0.5) / 1000, text, char_diff(want, text))
    return best


# --- the agent's own cases -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("expected", "found", "diff"),
    [
        ("abc", "abc", "abc"),
        ("Printn", "Println", "Print{+l+}n"),
        ("hello world", "hello there world", "hello {+there +}world"),
        ("cat", "dog", "{-cat-}{+dog+}"),
        ("foo1", "foo", "foo{-1-}"),
    ],
)
def test_char_diff_matches_the_agent(expected, found, diff):
    assert char_diff(expected, found) == diff


def test_a_multi_line_near_miss_matches_the_agent():
    near = find_near_miss("a := 1\nb := 2\nc := 3\nd := 4\n", "b := 2\nc := 33")
    assert near == NearMiss(line=2, similarity=0.929, found="b := 2\nc := 3", diff="b := 2\nc := 3{-3-}")


def test_an_xml_near_miss_shows_what_the_document_has():
    content = '<w:p>\n  <w:r>\n    <w:t xml:space="preserve">Old Text </w:t>\n  </w:r>\n</w:p>'
    near = find_near_miss(content, "<w:t>Old Text</w:t>")
    assert near is not None
    assert near.line == 3
    assert near.found == '    <w:t xml:space="preserve">Old Text </w:t>'
    assert near.diff == '{-<w:t>Old Text-}{+    <w:t xml:space="preserve">Old Text +}</w:t>'
    assert near.similarity < 0.7


def test_a_trailing_newline_in_the_search_keeps_newlines_in_the_windows():
    near = find_near_miss("one\ntwo\nthree\n", "twx\n")
    assert near is not None and near.found == "two\n" and near.line == 2


def test_nothing_to_compare_gives_no_near_miss():
    assert find_near_miss("", "x") is None


def test_content_over_the_cap_gives_no_near_miss():
    assert find_near_miss("a" * (MAX_CHARS + 1), "a") is None
    assert find_near_miss("a\n" * 10, "a", max_chars=5) is None


def test_runes_count_as_one_character():
    assert levenshtein("héllo", "hello") == 1
    assert similarity("é", "e") == 0.0
    assert char_diff("café", "cafe") == "caf{-é-}{+e+}"


def test_similarity_of_two_empty_strings_is_one():
    assert similarity("", "") == 1.0


def test_similarity_compares_only_the_first_2000_characters():
    a, b = "x" * 2000 + "a" * 500, "x" * 2000 + "b" * 900
    assert similarity(a, b) == 1.0


# --- the fast parts agree with the reference ---------------------------------------------------------------


@pytest.mark.parametrize("seed", range(40))
def test_levenshtein_agrees_with_the_textbook_algorithm(seed):
    rng = random.Random(seed)
    alphabet = "ab</>w:t \né"
    a = "".join(rng.choice(alphabet) for _ in range(rng.randrange(0, 90)))
    b = "".join(rng.choice(alphabet) for _ in range(rng.randrange(0, 90)))
    assert levenshtein(a, b) == textbook_levenshtein(a, b)


def test_levenshtein_of_long_strings_agrees_with_the_textbook_algorithm():
    rng = random.Random(7)
    a = "".join(rng.choice("abcd") for _ in range(400))
    b = "".join(rng.choice("abcd") for _ in range(350))
    assert levenshtein(a, b) == textbook_levenshtein(a, b)


@pytest.mark.parametrize("seed", range(25))
def test_find_near_miss_agrees_with_a_straight_port_of_the_agent(seed):
    rng = random.Random(seed)
    words = ["<w:p>", "</w:p>", "<w:r>", "<w:t>Hello</w:t>", "<w:t>World</w:t>", "  ", "<w:b/>", "x"]
    lines = ["".join(rng.choice(words) for _ in range(rng.randrange(1, 5))) for _ in range(rng.randrange(1, 30))]
    content = "\n".join(lines) + rng.choice(["", "\n"])
    start = rng.randrange(len(lines))
    want = "\n".join(lines[start : start + rng.randrange(1, 4)])
    want = want[: max(1, len(want) - rng.randrange(0, 4))] + rng.choice(["", "X", "\n"])
    assert find_near_miss(content, want) == reference_near_miss(content, want)


def test_a_large_part_is_searched_quickly_enough():
    """A 4 MB part (a long document's XML) with a three-line search: the worker has the call's 60 s."""
    import time

    line = '      <w:r><w:rPr><w:b/></w:rPr><w:t xml:space="preserve">Lorem ipsum dolor sit amet %d</w:t></w:r>'
    content = "\n".join(line % i for i in range(45_000))
    assert len(content) > 4_000_000
    want = (line % 31_337).replace("dolor", "dolour") + "\n" + line % 31_338 + "\n" + line % 31_339
    started = time.monotonic()
    near = find_near_miss(content, want, max_chars=len(content))
    took = time.monotonic() - started
    assert near is not None and near.line == 31_338
    assert not math.isclose(near.similarity, 1.0)
    assert took < 20, took
