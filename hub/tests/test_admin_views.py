"""Pure helpers behind the admin tools, for agent replies a healthy test agent never sends."""

import pytest

from ubique_hub.errors import AgentProtocolError
from ubique_hub.tools.admin import call_query, config_view, confirm_disabled

HUB = {"fileReadLineLimit": 1000, "fileWriteLineLimit": 50, "version": "0.1.0"}


def test_a_policy_reply_without_a_policy_object_is_a_protocol_error():
    with pytest.raises(AgentProtocolError) as caught:
        config_view("vps", HUB, {"file": "/etc/ubique-agent/policy.json"})
    assert 'Device "vps"' in str(caught.value) and "no policy object" in str(caught.value)


def test_an_empty_allow_list_is_called_out_and_null_lists_read_as_empty():
    reply = {"policy": {"allowedDirectories": None, "blockedCommands": None, "protectedPaths": None}}
    view = config_view("vps", HUB, reply)
    assert (view["allowedDirectories"], view["blockedCommands"], view["devicePolicy"]["protectedPaths"]) == ([], [], [])
    assert view["devicePolicy"]["agentLimits"] == {}
    assert "allowedDirectories is empty: the agent can reach every path its user can." in view["notes"]


def test_a_whole_float_max_results_is_an_int_limit():
    query = call_query({"maxResults": 2.0}, ["vps"])
    assert query.limit == 2 and isinstance(query.limit, int)


def test_a_shutdown_reply_must_confirm_that_remote_access_is_off():
    confirm_disabled("vps", {"disabled": True})
    for reply in ({}, {"disabled": False}, {"disabled": "yes"}):
        with pytest.raises(AgentProtocolError, match="did not confirm"):
            confirm_disabled("vps", reply)
