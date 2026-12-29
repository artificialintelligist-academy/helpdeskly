import os

import pytest
from fake_api import FakeApi
from fake_collector import FakeCollector
from fake_stripe import STRIPE_TEST_KEY

from helpdeskly.metrics import METRICS_ENDPOINT_VARIABLE

TEST_KEY = "sk-ant-a••••••••••••••••••••••"
# Claude Code sends the key in a header, which takes only ASCII characters.
CLAUDE_CODE_TEST_KEY = "helpdeskly-test-key-for-claude-code"
CREDENTIAL_VARIABLES = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_PROFILE",
    "ANTHROPIC_CONFIG_DIR",
    "ANTHROPIC_FEDERATION_RULE_ID",
    "ANTHROPIC_ORGANIZATION_ID",
    "ANTHROPIC_SERVICE_ACCOUNT_ID",
    "ANTHROPIC_WORKSPACE_ID",
    "ANTHROPIC_IDENTITY_TOKEN",
    "ANTHROPIC_IDENTITY_TOKEN_FILE",
)


@pytest.fixture(autouse=True)
def database(tmp_path, monkeypatch):
    """Give every test its own empty database, never the one in the home folder."""
    path = tmp_path / "helpdeskly.db"
    monkeypatch.setenv("HELPDESKLY_DB", str(path))
    return path


@pytest.fixture
def api_key(monkeypatch):
    """Set made-up keys, so Helpdeskly gets as far as calling Claude."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", TEST_KEY)
    monkeypatch.setenv("STRIPE_API_KEY", STRIPE_TEST_KEY)


@pytest.fixture
def ticket_key(monkeypatch):
    """Give every ticket the same key, so the tests know its whole request."""
    key = "7f3a91c2"
    monkeypatch.setattr("helpdeskly.ticket_writer.ticket_key", lambda: key)
    return key


@pytest.fixture
def no_credentials(tmp_path, monkeypatch):
    """Leave the SDK nothing to sign in with: no key, no federation, no profile.

    Besides the variables, the SDK looks for a profile in the home folder,
    so the home folder is an empty one.
    """
    for variable in CREDENTIAL_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))


@pytest.fixture
def fake_api(tmp_path, monkeypatch):
    """Answer the requests of Claude Code and of the client with a fake API.

    Claude Code reads many variables whose names start with CLAUDE or OTEL_,
    so it starts with none of them, and it keeps its own files in the test's folder.
    """
    for variable in list(os.environ):
        if variable.startswith(("CLAUDE", "OTEL_")):
            monkeypatch.delenv(variable)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", CLAUDE_CODE_TEST_KEY)
    monkeypatch.setenv("STRIPE_API_KEY", STRIPE_TEST_KEY)
    api = FakeApi()
    monkeypatch.setenv("ANTHROPIC_BASE_URL", api.url)
    api.start()
    yield api
    api.stop()


@pytest.fixture
def numbers(monkeypatch):
    """Send the metrics to a fake collector. The last ones leave when the page stops.

    A test that also needs fake_api asks for it first, because it takes away
    the variables that say where the metrics go.
    """
    collector = FakeCollector()
    monkeypatch.setenv(METRICS_ENDPOINT_VARIABLE, f"{collector.url}/v1/metrics")
    collector.start()
    yield collector
    collector.stop()