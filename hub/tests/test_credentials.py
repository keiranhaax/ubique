"""The hub's own credentials: the device tokens and the hub secret.

They are checked when the hub loads them (a bad file stops startup, naming the file but never its
content), and their exact values never leave the hub: the call pipeline replaces them with a marker
in every reply, error, log line and audit record.
"""

import json
import os
import sqlite3
import stat
import struct
from pathlib import Path

import pytest

from conftest import set_access_list
from ubique_hub.credentials import (
    HIDDEN,
    MIN_CHARS,
    CredentialError,
    SecretFilter,
    acl_lets_others_in,
    read_credential,
)

TOKEN = "Zq7-tok_" + "9fA3" * 8
"""A valid credential: 40 visible ASCII characters."""


def write_private(path: Path, data: bytes, mode: int = 0o600) -> Path:
    path.write_bytes(data)
    path.chmod(mode)
    return path


# --- loading -------------------------------------------------------------------------------------


def test_a_credential_is_read_without_its_surrounding_whitespace(tmp_path):
    path = write_private(tmp_path / "vps.token", f"  {TOKEN}\r\n".encode())
    assert read_credential(path, "device vps token") == TOKEN


def test_the_minimum_length_matches_the_agent():
    assert MIN_CHARS == 32


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        (b"", "is empty"),
        (b" \n\n", "is empty"),
        (TOKEN[:31].encode(), "shorter than 32 characters"),
        (TOKEN[:20].encode() + b"\x07" + TOKEN[20:].encode(), "cannot go in an HTTP header"),
        (TOKEN[:20].encode() + b"\x1b[31m" + TOKEN[20:].encode(), "cannot go in an HTTP header"),
        (TOKEN.encode() + b" " + TOKEN.encode(), "cannot go in an HTTP header"),
        (TOKEN.encode() + b"\t" + TOKEN.encode(), "cannot go in an HTTP header"),
        (TOKEN.encode() + b"\r\nX-Injected: yes", "cannot go in an HTTP header"),
        (TOKEN.encode() + b"\x7f", "cannot go in an HTTP header"),
        ("é".encode() + TOKEN.encode(), "cannot go in an HTTP header"),
        (b"\xff" + TOKEN.encode(), "cannot go in an HTTP header"),
    ],
    ids=["empty", "blank", "short", "bell", "escape", "space", "tab", "crlf", "delete", "non-ascii", "not-utf8"],
)
def test_a_bad_credential_stops_startup_naming_the_file_but_not_its_content(tmp_path, content, problem):
    path = write_private(tmp_path / "vps.token", content)
    with pytest.raises(CredentialError, match=problem) as info:
        read_credential(path, "device vps token")
    message = str(info.value)
    assert str(path) in message
    assert "device vps token" in message
    assert TOKEN[:12] not in message and TOKEN[-12:] not in message


@pytest.mark.parametrize("mode", [0o640, 0o620, 0o604, 0o602, 0o660, 0o644, 0o666])
def test_a_credential_its_group_or_other_users_can_read_or_change_is_refused(tmp_path, mode):
    path = write_private(tmp_path / "hub_secret", TOKEN.encode(), mode)
    with pytest.raises(CredentialError, match=f"has mode 0{mode:o}.*chmod 600") as info:
        read_credential(path, "the hub secret")
    assert TOKEN not in str(info.value)


@pytest.mark.parametrize("mode", [0o600, 0o400])
def test_a_private_credential_is_accepted(tmp_path, mode):
    path = write_private(tmp_path / "hub_secret", TOKEN.encode(), mode)
    assert read_credential(path, "the hub secret") == TOKEN


READ = 4
SOMEONE_ELSE = os.geteuid() + 1
SOME_GROUP = os.getegid() + 1


def test_a_credential_systemd_hands_to_the_hubs_own_user_is_accepted(tmp_path):
    """LoadCredential= gives a service root's 0400 file plus a read entry for the service's user in the
    file's access list. stat reports that as 0440: with an access list the group bits hold its mask."""
    path = write_private(tmp_path / "hub_secret", TOKEN.encode(), 0o400)
    set_access_list(path, users=[(os.geteuid(), READ)])
    assert stat.S_IMODE(path.stat().st_mode) == 0o440
    assert read_credential(path, "the hub secret") == TOKEN


@pytest.mark.parametrize(
    "entries",
    [
        {"users": [(SOMEONE_ELSE, READ)]},
        {"users": [(os.geteuid(), READ), (SOMEONE_ELSE, READ)]},
        {"group": READ},
        {"groups": [(SOME_GROUP, READ)]},
        {"users": [(os.geteuid(), READ)], "other": READ},
    ],
    ids=["another-user", "hub-user-and-another", "owning-group", "another-group", "everyone"],
)
def test_a_credential_whose_access_list_lets_anyone_else_in_is_refused(tmp_path, entries):
    path = set_access_list(write_private(tmp_path / "hub_secret", TOKEN.encode(), 0o400), **entries)
    with pytest.raises(CredentialError, match="has an access list .*setfacl -b") as info:
        read_credential(path, "the hub secret")
    assert str(path) in str(info.value)
    assert TOKEN not in str(info.value)


def test_an_access_list_entry_that_its_mask_switches_off_lets_nobody_in(tmp_path):
    path = write_private(tmp_path / "hub_secret", TOKEN.encode(), 0o400)
    set_access_list(path, users=[(SOMEONE_ELSE, READ)], groups=[(SOME_GROUP, READ)], mask=0)
    assert read_credential(path, "the hub secret") == TOKEN


@pytest.mark.parametrize(
    "acl",
    [struct.pack("<I", 3) + struct.pack("<HHI", 0x01, READ, 0xFFFFFFFF), struct.pack("<I", 2) + b"\x01\x00\x04", b""],
    ids=["another-version", "a-cut-entry", "empty"],
)
def test_an_access_list_in_a_form_the_hub_does_not_know_counts_as_open(acl):
    assert acl_lets_others_in(acl, me=os.geteuid())


def test_a_missing_credential_is_reported(tmp_path):
    with pytest.raises(CredentialError, match="cannot read the hub secret .*absent"):
        read_credential(tmp_path / "absent", "the hub secret")


# --- the filter ----------------------------------------------------------------------------------

OTHER = "0123456789abcdef" * 4


def test_the_filter_hides_every_occurrence_of_every_value():
    hide = SecretFilter([TOKEN, OTHER])
    assert hide.text(f"a {TOKEN} b{OTHER}c {TOKEN}") == f"a {HIDDEN} b{HIDDEN}c {HIDDEN}"
    assert hide.text("nothing secret here") == "nothing secret here"


def test_the_filter_hides_the_longer_of_two_overlapping_values_whole():
    longer = TOKEN + "-extended-part"
    assert SecretFilter([TOKEN, longer]).text(f"[{longer}]") == f"[{HIDDEN}]"


def test_the_filter_also_hides_a_value_in_its_json_escaped_form():
    quoted = 'abc"def\\ghi' + "x" * 30
    hide = SecretFilter([quoted])
    assert hide.text(json.dumps({"v": quoted})) == json.dumps({"v": HIDDEN})
    assert hide.text(quoted) == HIDDEN


def test_the_filter_walks_json_values_and_leaves_other_types_alone():
    hide = SecretFilter([TOKEN])
    value = {"command": f"echo {TOKEN}", "nested": [TOKEN, 3, None, {TOKEN: True}], "n": 1.5}
    assert hide.value(value) == {"command": f"echo {HIDDEN}", "nested": [HIDDEN, 3, None, {HIDDEN: True}], "n": 1.5}
    assert value["command"] == f"echo {TOKEN}"


def test_an_empty_filter_changes_nothing():
    hide = SecretFilter()
    assert hide.text(TOKEN) == TOKEN
    assert hide.value({"a": [TOKEN]}) == {"a": [TOKEN]}


# --- through MCP ---------------------------------------------------------------------------------


def audit_rows(hub) -> list[tuple]:
    with sqlite3.connect(hub.settings.state_dir / "audit.sqlite3") as db:
        return db.execute("SELECT tool, device_id, arguments, result FROM calls").fetchall()


def test_a_command_that_prints_a_device_token_shows_the_marker_in_the_reply_and_the_audit(make_hub, real_agent):
    token = real_agent.token_file.read_text().strip()
    hub = make_hub(real_agent)
    reply = hub.call("start_process", command=f"cat {real_agent.token_file}", timeout_ms=5000)
    assert not reply.is_error
    assert HIDDEN in reply.text
    assert token not in reply.text
    history = hub.call("get_recent_tool_calls", toolName="start_process")
    assert HIDDEN in history.text and token not in history.text
    [row] = [row for row in audit_rows(hub) if row[0] == "start_process"]
    assert HIDDEN in row[3]
    assert token not in repr(audit_rows(hub))


def test_the_hub_secret_in_a_command_is_hidden_in_the_reply_and_the_audited_arguments(make_hub, real_agent):
    hub = make_hub(real_agent)
    reply = hub.call("start_process", command=f"echo {hub.secret}", timeout_ms=5000)
    assert not reply.is_error
    assert hub.secret not in reply.text and HIDDEN in reply.text
    [(_, device_id, arguments, result)] = [row for row in audit_rows(hub) if row[0] == "start_process"]
    assert device_id == "test"
    assert json.loads(arguments)["command"] == f"echo {HIDDEN}"
    assert hub.secret not in result
