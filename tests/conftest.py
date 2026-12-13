import pytest


@pytest.fixture(autouse=True)
def database(tmp_path, monkeypatch):
    """Give every test its own empty database, never the one in the home folder."""
    path = tmp_path / "helpdeskly.db"
    monkeypatch.setenv("HELPDESKLY_DB", str(path))
    return path