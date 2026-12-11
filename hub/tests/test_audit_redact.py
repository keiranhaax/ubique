"""Redaction for the audit log: what is hidden, and what must be left alone.

redact_text and redact_arguments are pure; the audit sink calls them before anything is stored.
"""

import pytest

from ubique_hub.redact import KEY_MARKER, MARKER, looks_secret, redact_arguments, redact_text

GITHUB_CLASSIC = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
GITHUB_FINE = "github_pat_" + "11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyzABCDEFGHIJ"
ANTHROPIC = "sk-ant-api03-" + "Zx9Yw8Vu7Ts6Rq5Po4Nm3Lk2Ji1Hg0Fe-dcbaZYXW"
OPENAI = "sk-proj-" + "abcDEF123ghiJKL456mnoPQR789"
SLACK = "xoxb-" + "123456789012-1234567890123-AbCdEfGhIjKlMnOpQrStUvWx"
AWS = "AKIA" + "IOSFODNN7EXAMPLE"
TAILSCALE = "tskey-auth-" + "kAbCdEf1CNTRL-0123456789abcdefABCDEF"
JWT = "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0NTY3ODkwIn0" + ".dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
PRIVATE_KEY = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW\n"
    "QyNTUxOQAAACDfakefakefakefakefakefakefakefakefakefakefakeAAAA\n"
    "-----END OPENSSH PRIVATE KEY-----"
)


@pytest.mark.parametrize(
    "token", [GITHUB_CLASSIC, GITHUB_FINE, ANTHROPIC, OPENAI, SLACK, AWS, TAILSCALE, JWT], ids=lambda t: t[:6]
)
def test_token_shapes_are_redacted_wherever_they_appear(token):
    text = f"the value is {token} and more"
    assert redact_text(text) == f"the value is {MARKER} and more"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("export API_KEY=abc123", f"export API_KEY={MARKER}"),
        ("GITHUB_TOKEN='quoted value'", f"GITHUB_TOKEN='{MARKER}'"),
        ('DB_PASSWORD="hunter2 with spaces"', f'DB_PASSWORD="{MARKER}"'),
        ("mysql --password=hunter2 db", f"mysql --password={MARKER} db"),
        ("app --token abc123def --verbose", f"app --token {MARKER} --verbose"),
        ("https://x.test/cb?code=1&api_key=abc123&page=2", f"https://x.test/cb?code=1&api_key={MARKER}&page=2"),
        ('{"password": "hunter2", "user": "alice"}', f'{{"password": "{MARKER}", "user": "alice"}}'),
        ("{'client_secret': 'abc'}", f"{{'client_secret': '{MARKER}'}}"),
        ('{"apiKey":"abc"}', f'{{"apiKey":"{MARKER}"}}'),
        ("db:\n  password: hunter2\n  host: localhost", f"db:\n  password: {MARKER}\n  host: localhost"),
        ("- auth: user:pass", f"- auth: {MARKER}"),
        ('curl -H "X-Api-Key: abc123" https://x.test', f'curl -H "X-Api-Key: {MARKER}" https://x.test'),
        ("SESSION_SECRET=s3cr3t", f"SESSION_SECRET={MARKER}"),
        ("aws_secret_access_key = wJalrXUtnFEMI/K7MDENG", f"aws_secret_access_key = {MARKER}"),
        ("PRIVATE_KEY=abc", f"PRIVATE_KEY={MARKER}"),
        ("passphrase=correct-horse", f"passphrase={MARKER}"),
        ("credentials=abc", f"credentials={MARKER}"),
    ],
)
def test_secret_looking_keys_lose_their_values(text, expected):
    assert redact_text(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Authorization: Bearer abc.def.ghi", f"Authorization: Bearer {MARKER}"),
        ("Authorization: abc123", f"Authorization: {MARKER}"),
        ('curl -H "Authorization: Basic dXNlcjpwYXNz" x', f'curl -H "Authorization: Basic {MARKER}" x'),
        ("Cookie: session=abc; csrftoken=xyz; theme=dark", f"Cookie: {MARKER}"),
        ('{"Cookie": "a=b; c=d", "Accept": "text/html"}', f'{{"Cookie": "{MARKER}", "Accept": "text/html"}}'),
        ('{"Authorization": "Bearer abc.def.ghi"}', f'{{"Authorization": "{MARKER}"}}'),
        (
            "requests.get(u, headers=h, auth='Bearer 0123456789abcdef0123')",
            f"requests.get(u, headers=h, auth='{MARKER}')",
        ),
        ("send Bearer 0123456789abcdefABCDEF along", f"send Bearer {MARKER} along"),
    ],
)
def test_authorization_and_bearer_credentials_are_redacted(text, expected):
    assert redact_text(text) == expected


def test_credentials_in_urls_are_redacted_but_the_user_and_host_stay():
    text = "psql postgres://alice:hunter2@localhost:5432/app"
    assert redact_text(text) == f"psql postgres://alice:{MARKER}@localhost:5432/app"


def test_private_key_blocks_are_replaced_whole():
    text = f"before\n{PRIVATE_KEY}\nafter"
    assert redact_text(text) == f"before\n{KEY_MARKER}\nafter"


def test_a_private_key_cut_off_before_its_end_line_is_redacted_to_the_end():
    text = "key follows\n-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAfake"
    assert redact_text(text) == f"key follows\n{KEY_MARKER}"


def test_a_private_key_inside_json_escaped_text_is_redacted():
    escaped = PRIVATE_KEY.replace("\n", "\\n")
    assert redact_text(f'{{"content": "{escaped}"}}') == f'{{"content": "{KEY_MARKER}"}}'


@pytest.mark.parametrize(
    "text",
    [
        "monkey=banana keyboard=us turkey: roast",
        "max_tokens=4096 TOKEN_LIMIT=200 token_count: 52",
        "PWD=/home/alice OLDPWD=/tmp",
        "SSH_AUTH_SOCK=/tmp/ssh-x/agent.1 XDG_SESSION_TYPE=tty",
        "ubique-agent-check --url http://h:1 --token-file ~/.config/ubique-agent/token",
        "TOKEN_FILE=/run/creds/vps.token password_file=/run/secrets/db",
        'TOKEN=$(cat ~/.config/ubique-agent/token) && curl -H "Authorization: Bearer $TOKEN" x',
        "Started search session: search_1_abc (pattern TODO)",
        "the bearer of this message pays the token cost",
        "author=Alice authenticated=true oauth_scopes=repo",
        "pip install scikit-learn; task-runner-with-a-very-long-name-here",
        "AKIAshort ghp_short sk-learn xoxb-1",
        "if token == other: pass\nif password != expected: fail()",
        '{"auth": true, "token": null, "password": ""}',
        "fileReadLineLimit=1000 fileWriteLineLimit=50",
        "plain prose that mentions passwords, tokens, keys and cookies.",
        "",
    ],
)
def test_ordinary_text_is_left_alone(text):
    assert redact_text(text) == text


@pytest.mark.parametrize(
    "text",
    [
        f"API_KEY={GITHUB_CLASSIC}",
        f"Authorization: Bearer {JWT}",
        f'{{"password": "x", "k": "{ANTHROPIC}"}}',
        f"before\n{PRIVATE_KEY}",
        "token=[REDACTED] and password: [REDACTED]",
    ],
)
def test_redaction_is_idempotent(text):
    once = redact_text(text)
    assert redact_text(once) == once


@pytest.mark.parametrize(
    ("key", "secret"),
    [
        ("GITHUB_TOKEN", True),
        ("apiKey", True),
        ("APIKey", True),
        ("x-api-key", True),
        ("sessionId", True),
        ("client_secret", True),
        ("Authorization", True),
        ("set-cookie", True),
        ("passwd", True),
        ("key", True),
        ("monkey", False),
        ("keyboard", False),
        ("max_tokens", False),
        ("token_file", False),
        ("SSH_KEY_PATH", False),
        ("author", False),
        ("fileReadLineLimit", False),
        ("path", False),
    ],
)
def test_which_keys_look_secret(key, secret):
    assert looks_secret(key) is secret


def test_argument_values_are_scanned_and_nested_secret_keys_are_redacted():
    arguments = {
        "command": f"echo GITHUB_TOKEN={GITHUB_CLASSIC}",
        "timeout_ms": 3000,
        "paths": ["/tmp/a", f"/tmp/{AWS}"],
        "options": {"password": "hunter2", "depth": 2, "enabled": True, "nested": {"api_key": 12345}},
    }
    assert redact_arguments(arguments) == {
        "command": f"echo GITHUB_TOKEN={MARKER}",
        "timeout_ms": 3000,
        "paths": ["/tmp/a", f"/tmp/{MARKER}"],
        "options": {"password": MARKER, "depth": 2, "enabled": True, "nested": {"api_key": MARKER}},
    }


def test_top_level_argument_names_are_schema_names_and_keep_their_values():
    """set_config_value's "key" names a config key; it is not a secret."""
    arguments = {"key": "fileReadLineLimit", "value": 500, "sessionId": "search_7_abc", "deviceId": "vps"}
    assert redact_arguments(arguments) == arguments


def test_redact_arguments_does_not_change_its_input():
    arguments = {"options": {"password": "hunter2"}}
    redact_arguments(arguments)
    assert arguments == {"options": {"password": "hunter2"}}
