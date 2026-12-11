"""Hub-side settings that Claude can change with set_config_value, kept in the state directory."""

import json

import pytest

from ubique_hub.config import ConfigError
from ubique_hub.errors import ToolInputError
from ubique_hub.runtime_config import RuntimeConfig


def test_defaults_match_desktop_commander(tmp_path):
    config = RuntimeConfig(tmp_path / "runtime-config.json")
    assert config.as_dict() == {"fileReadLineLimit": 1000, "fileWriteLineLimit": 50}
    assert config.get("fileReadLineLimit") == 1000


def test_a_change_is_saved_and_survives_a_restart(tmp_path):
    path = tmp_path / "runtime-config.json"
    RuntimeConfig(path).set("fileReadLineLimit", 200)
    assert json.loads(path.read_text()) == {"fileReadLineLimit": 200}
    assert path.stat().st_mode & 0o777 == 0o600
    assert RuntimeConfig(path).get("fileReadLineLimit") == 200
    assert RuntimeConfig(path).get("fileWriteLineLimit") == 50


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("colour", 1, "Unknown config key 'colour'"),
        ("fileReadLineLimit", 0, "fileReadLineLimit must be a positive integer"),
        ("fileReadLineLimit", "100", "fileReadLineLimit must be a positive integer"),
        ("fileWriteLineLimit", True, "fileWriteLineLimit must be a positive integer"),
        ("fileWriteLineLimit", 2.5, "fileWriteLineLimit must be a positive integer"),
    ],
)
def test_bad_changes_are_refused(tmp_path, key, value, message):
    config = RuntimeConfig(tmp_path / "runtime-config.json")
    with pytest.raises(ToolInputError, match=message):
        config.set(key, value)
    assert config.as_dict() == {"fileReadLineLimit": 1000, "fileWriteLineLimit": 50}


def test_a_whole_number_float_is_accepted(tmp_path):
    config = RuntimeConfig(tmp_path / "runtime-config.json")
    config.set("fileWriteLineLimit", 80.0)
    assert config.get("fileWriteLineLimit") == 80


def test_without_a_path_changes_stay_in_memory():
    config = RuntimeConfig(None)
    config.set("fileReadLineLimit", 10)
    assert config.get("fileReadLineLimit") == 10


@pytest.mark.parametrize("text", ["{not json", '{"colour": 1}', '{"fileReadLineLimit": -1}', "[1]"])
def test_a_damaged_file_stops_startup(tmp_path, text):
    path = tmp_path / "runtime-config.json"
    path.write_text(text)
    with pytest.raises(ConfigError, match=str(path)):
        RuntimeConfig(path)
