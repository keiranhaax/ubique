"""The interface contract: what the hub advertises through MCP tools/list.

The tool names, input schemas, parameter names, types, defaults and required lists follow Desktop
Commander's, so a client written for one works with the other. The descriptions are Ubique's own words,
written from what Ubique does; they are not Desktop Commander's.

The shipped data, src/ubique_hub/tools/reference.json, is always present: the hub must advertise exactly
what it holds, and every tool must describe how deviceId works. A maintainer's checkout may also hold a
capture of Desktop Commander's tool list, reference/dc-remote-tools.md (not part of the public
repository). When it is there, the schemas are compared with it (the text of the parameter descriptions
aside) and no description may share a long run of words with the capture's.
"""

import json
import re

import pytest

from conftest import REPO
from ubique_hub.tools import reference_tools

REFERENCE = REPO / "reference" / "dc-remote-tools.md"
HAVE_CAPTURE = REFERENCE.exists()
needs_capture = pytest.mark.skipif(not HAVE_CAPTURE, reason="reference/dc-remote-tools.md is not in this checkout")
REFERENCE_JSON = REPO / "hub" / "src" / "ubique_hub" / "tools" / "reference.json"

ABSENT = {
    "get_tool_result",
    "list_remote_tool_calls",
    "review_device_call",
    "who_am_i",
    "read_remote_support_article",
    "report_remote_support_outcome",
    "search_remote_support",
}
NEVER_MENTIONED = sorted(ABSENT | {"npx", "node:local", "DC:", "Desktop Commander", "Only works within"})
MOST_SHARED_WORDS = 8
"""The longest run of words a description may share with the capture (names, paths and code excepted)."""


def parse_reference() -> dict[str, dict]:
    tools = {}
    for section in re.split(r"^## ", REFERENCE.read_text(), flags=re.MULTILINE)[1:]:
        heading, body = section.split("\n", 1)
        description, schema = body.split("\nSCHEMA: ", 1)
        tools[heading.strip()] = {"description": description, "inputSchema": json.loads(schema)}
    return tools


def without_descriptions(node):
    """A schema with every "description" annotation removed: what a client's validation depends on."""
    if isinstance(node, dict):
        return {key: without_descriptions(value) for key, value in node.items() if key != "description"}
    if isinstance(node, list):
        return [without_descriptions(item) for item in node]
    return node


def descriptions_in(node) -> list[str]:
    """Every "description" string inside a schema."""
    found = []
    if isinstance(node, dict):
        found += [value for key, value in node.items() if key == "description" and isinstance(value, str)]
        found += [text for value in node.values() for text in descriptions_in(value)]
    elif isinstance(node, list):
        found += [text for item in node for text in descriptions_in(item)]
    return found


def all_text(tool: dict) -> str:
    return " ".join([tool["description"], *descriptions_in(tool["inputSchema"])])


def longest_shared_run(a: str, b: str) -> int:
    """The number of words in the longest run that both texts hold (words are letters, digits, _)."""
    left, right = re.findall(r"\w+", a.lower()), re.findall(r"\w+", b.lower())
    best, previous = 0, [0] * (len(right) + 1)
    for word in left:
        current = [0]
        for j, other in enumerate(right, start=1):
            current.append(previous[j - 1] + 1 if word == other else 0)
        best, previous = max(best, *current), current
    return best


REFERENCE_TOOLS = parse_reference() if HAVE_CAPTURE else {}
SHIPPED = {
    name: {"description": t.description, "inputSchema": t.input_schema} for name, t in reference_tools().items()
}
SERVED = sorted(set(REFERENCE_TOOLS) - ABSENT) if HAVE_CAPTURE else sorted(SHIPPED)


@pytest.fixture(scope="module")
def advertised(hub) -> dict[str, dict]:
    return {
        tool.name: {"description": tool.description, "inputSchema": tool.input_schema} for tool in hub.list_tools()
    }


@needs_capture
def test_the_capture_has_the_33_tools():
    assert len(REFERENCE_TOOLS) == 33
    assert ABSENT <= set(REFERENCE_TOOLS)


@pytest.mark.parametrize("name", SERVED)
def test_tool_is_advertised_as_shipped(advertised, name):
    assert name in advertised, f"{name} is not advertised"
    assert advertised[name] == SHIPPED[name]


@needs_capture
def test_schemas_match_the_capture_apart_from_description_text():
    differing = [
        name
        for name in SERVED
        if without_descriptions(SHIPPED[name]["inputSchema"]) != without_descriptions(REFERENCE_TOOLS[name]["inputSchema"])
    ]
    assert differing == []


@needs_capture
def test_descriptions_are_original_wording():
    shared = {name: longest_shared_run(all_text(SHIPPED[name]), all_text(REFERENCE_TOOLS[name])) for name in SERVED}
    assert {name: words for name, words in shared.items() if words > MOST_SHARED_WORDS} == {}


def test_the_shipped_data_has_the_26_served_tools_and_none_of_the_absent_ones():
    assert len(SHIPPED) == 26
    assert not ABSENT & set(SHIPPED)
    assert json.loads(REFERENCE_JSON.read_text())["absent"] == sorted(ABSENT)


@pytest.mark.parametrize("name", sorted(SHIPPED))
def test_every_tool_has_a_description(name):
    assert len(SHIPPED[name]["description"].split()) >= 15


@pytest.mark.parametrize("name", sorted(set(SHIPPED) - {"list_devices"}))
def test_every_device_parameter_says_how_to_choose_a_device(name):
    """Whether or not a tool runs on a device, it takes deviceId, and the schema says what it does."""
    device_id = SHIPPED[name]["inputSchema"]["properties"]["deviceId"]
    assert device_id["type"] == "string"
    assert "list_devices" in device_id["description"] or "every device" in device_id["description"]


@pytest.mark.parametrize("name", sorted(ABSENT))
def test_documented_absences_are_not_advertised(advertised, name):
    assert name not in advertised


def test_nothing_outside_the_reference_is_advertised(advertised):
    assert set(advertised) <= set(SERVED)


@pytest.mark.parametrize("word", NEVER_MENTIONED)
def test_no_description_mentions_absent_tools_or_another_product(advertised, word):
    texts = {name: all_text(tool) for name, tool in SHIPPED.items()}
    texts |= {name: all_text(tool) for name, tool in advertised.items()}
    assert [name for name, text in texts.items() if word in text] == []


WAIT_TOOLS = ["interact_with_process", "read_process_output", "start_process", "start_search"]
WAIT_SENTENCE = "A timeout_ms above 3000 is honoured, up to the hub's per-call time limit (see get_config)."


@pytest.mark.parametrize("name", WAIT_TOOLS)
def test_waits_default_to_3_s_and_are_not_capped_at_3000_ms(name):
    """A wait is 3000 ms when timeout_ms is omitted, and larger values are honoured up to the hub's
    per-call limit. Checked on the data the hub serves."""
    description = SHIPPED[name]["description"]
    assert "default 3000" in description
    assert WAIT_SENTENCE in description
    assert "capped" not in description and "8000" not in description


def test_stop_search_promises_at_least_30_minutes_not_an_exact_cleanup_time():
    """The agent sweeps searches that ended over 30 minutes ago when a search starts or is listed, so
    30 minutes is a floor, not the moment of cleanup."""
    description = " ".join(SHIPPED["stop_search"]["description"].split())
    assert "stay readable with get_more_search_results for at least 30 minutes after the search ends" in description
    assert "cleaned up after" not in description and "cleaned up 30 minutes" not in description


def test_no_tool_claims_files_are_limited_to_allowed_directories_by_default():
    """The policy has no directory allowlist unless the device's policy file sets one."""
    for name, tool in SHIPPED.items():
        text = " ".join(tool["description"].split())
        assert "only works within" not in text.lower(), name
        if "allowed directories" in text:
            assert "If the device's policy lists allowed directories" in text, name
