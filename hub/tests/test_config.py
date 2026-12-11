"""Hub settings: parsed once at startup from the --config TOML file."""

from pathlib import Path

import pytest

from ubique_hub.config import Budgets, ConfigError, Settings, load_settings

SYSTEMD_ENV = {"STATE_DIRECTORY": "/var/lib/ubique-hub", "CREDENTIALS_DIRECTORY": "/run/credentials/ubique-hub.service"}


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "hub.toml"
    path.write_text(text)
    return path


def test_defaults_come_from_the_plan_and_systemd_environment():
    settings = load_settings(None, env=SYSTEMD_ENV)
    assert settings == Settings(
        host="127.0.0.1",
        port=3490,
        mcp_path="/mcp",
        secret_header="X-Ubique-Hub-Secret",
        secret_credential="hub_secret",
        devices_file=Path("/etc/ubique-hub/devices.yaml"),
        state_dir=Path("/var/lib/ubique-hub"),
        credentials_dir=Path("/run/credentials/ubique-hub.service"),
        poll_interval_s=30.0,
        budgets=Budgets(wall_time_s=60.0, response_chars=100_000),
    )


def test_a_config_file_overrides_defaults(tmp_path):
    path = write(
        tmp_path,
        """
host = "127.0.0.1"
port = 3499
mcp_path = "/hub/mcp"
secret_header = "X-Other-Secret"
secret_credential = "other_secret"
devices_file = "/srv/devices.yaml"
state_dir = "/srv/state"
credentials_dir = "/srv/creds"
poll_interval_s = 5
wall_time_s = 30
response_chars = 50000
""",
    )
    settings = load_settings(path, env={})
    assert settings.port == 3499
    assert settings.mcp_path == "/hub/mcp"
    assert settings.secret_header == "X-Other-Secret"
    assert settings.secret_credential == "other_secret"
    assert settings.devices_file == Path("/srv/devices.yaml")
    assert settings.state_dir == Path("/srv/state")
    assert settings.credentials_dir == Path("/srv/creds")
    assert settings.poll_interval_s == 5.0
    assert settings.budgets == Budgets(wall_time_s=30.0, response_chars=50_000)


def test_the_largest_budgets_are_accepted():
    settings = load_settings(None, env=SYSTEMD_ENV, overrides={"wall_time_s": 240, "response_chars": 150_000})
    assert settings.budgets == Budgets(wall_time_s=240.0, response_chars=150_000)


def test_state_directory_takes_the_first_of_several_systemd_paths():
    settings = load_settings(None, env={**SYSTEMD_ENV, "STATE_DIRECTORY": "/var/lib/a:/var/lib/b"})
    assert settings.state_dir == Path("/var/lib/a")


def test_overrides_win_over_the_file(tmp_path):
    path = write(tmp_path, "port = 3499\n")
    settings = load_settings(path, env=SYSTEMD_ENV, overrides={"port": 3500, "devices_file": "/x/devices.yaml"})
    assert settings.port == 3500
    assert settings.devices_file == Path("/x/devices.yaml")


def test_settings_are_frozen():
    settings = load_settings(None, env=SYSTEMD_ENV)
    with pytest.raises(AttributeError):
        settings.port = 1  # type: ignore[misc]


def test_credential_path_joins_a_plain_name():
    settings = load_settings(None, env=SYSTEMD_ENV)
    assert settings.credential_path("vps.token") == Path("/run/credentials/ubique-hub.service/vps.token")


@pytest.mark.parametrize("name", ["", "../secret", "a/b", ".", ".."])
def test_credential_path_refuses_anything_but_a_file_name(name):
    settings = load_settings(None, env=SYSTEMD_ENV)
    with pytest.raises(ConfigError, match="credential name"):
        settings.credential_path(name)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("port = 'x'\n", "port must be an integer"),
        ("port = 0\n", "port must be between 1 and 65535"),
        ("port = 70000\n", "port must be between 1 and 65535"),
        ("port = true\n", "port must be an integer"),
        ("listen = 1\n", "unknown setting 'listen'"),
        ("mcp_path = 'mcp'\n", "mcp_path must start with '/'"),
        ("secret_header = 'bad header'\n", "secret_header is not a valid HTTP header name"),
        ("poll_interval_s = 0\n", "poll_interval_s must be greater than 0"),
        ("wall_time_s = -1\n", "wall_time_s must be greater than 0"),
        ("wall_time_s = 300\n", "wall_time_s must be at most 240"),
        ("response_chars = 10\n", "response_chars must be at least 1000"),
        ("response_chars = 150001\n", "response_chars must be at most 150000"),
        ("host = ''\n", "host must not be empty"),
        ("devices_file = 3\n", "devices_file must be a string"),
        ("port = \n", "is not valid TOML"),
    ],
)
def test_a_bad_file_stops_startup_with_a_clear_message(tmp_path, text, message):
    path = write(tmp_path, text)
    with pytest.raises(ConfigError, match=message) as info:
        load_settings(path, env=SYSTEMD_ENV)
    assert str(path) in str(info.value)


def test_the_example_config_is_valid_and_matches_the_defaults():
    example = Path(__file__).parents[1] / "deploy" / "hub.example.toml"
    assert load_settings(example, env=SYSTEMD_ENV) == load_settings(None, env=SYSTEMD_ENV)


def test_a_missing_file_is_reported(tmp_path):
    with pytest.raises(ConfigError, match="cannot read"):
        load_settings(tmp_path / "absent.toml", env=SYSTEMD_ENV)


@pytest.mark.parametrize(
    ("missing", "message"),
    [("STATE_DIRECTORY", "state_dir is not set"), ("CREDENTIALS_DIRECTORY", "credentials_dir is not set")],
)
def test_directories_must_come_from_the_file_or_systemd(missing, message):
    env = {k: v for k, v in SYSTEMD_ENV.items() if k != missing}
    with pytest.raises(ConfigError, match=message):
        load_settings(None, env=env)
