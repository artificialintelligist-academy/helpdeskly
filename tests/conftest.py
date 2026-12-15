import pytest

TEST_KEY = "sk-ant-a••••••••••••••••••••••"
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
    """Set a made-up API key, so Helpdeskly gets as far as calling Claude."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", TEST_KEY)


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