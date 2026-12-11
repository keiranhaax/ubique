"""The @tool decorator that tool modules use to declare reference tools."""

import pytest

from ubique_hub import tools
from ubique_hub.tools import registered_tools, tool


@pytest.fixture
def empty_registry(monkeypatch):
    monkeypatch.setattr(tools, "_REGISTRY", {})


async def handler(call):
    return "ok"


def test_a_tool_takes_its_description_and_schema_from_the_reference(empty_registry):
    tool("get_file_info")(handler)
    spec = registered_tools()["get_file_info"]
    reference = tools.reference_tools()["get_file_info"]
    assert (spec.description, spec.input_schema) == (reference.description, reference.input_schema)
    assert spec.handler is handler
    assert spec.to_mcp().input_schema == reference.input_schema


def test_device_tools_are_those_whose_schema_has_device_id(empty_registry):
    tool("get_file_info")(handler)
    tool("list_devices")(handler)
    tool("get_usage_stats", on_device=False)(handler)
    specs = registered_tools()
    assert specs["get_file_info"].on_device is True
    assert specs["list_devices"].on_device is False
    assert specs["get_usage_stats"].on_device is False


def test_registered_tools_follow_reference_order(empty_registry):
    tool("write_file")(handler)
    tool("create_directory")(handler)
    assert list(registered_tools()) == ["create_directory", "write_file"]


def test_only_reference_tools_can_be_registered(empty_registry):
    with pytest.raises(ValueError, match="'who_am_i' is not a tool in reference.json"):
        tool("who_am_i")
    with pytest.raises(ValueError, match="not a tool"):
        tool("run_anything")


def test_a_tool_cannot_be_registered_twice(empty_registry):
    tool("get_file_info")(handler)
    with pytest.raises(ValueError, match="registered twice"):
        tool("get_file_info")(handler)


def test_the_server_registers_list_devices():
    import ubique_hub.server  # noqa: F401

    assert registered_tools()["list_devices"].on_device is False
