import pytest

TEST_KEY = "sk-ant-a••••••••••••••••••••••"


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