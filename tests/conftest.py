import os

import psycopg
import pytest
from fake_api import FakeApi
from fake_collector import FakeCollector
from fake_stripe import STRIPE_TEST_KEY
from psycopg.conninfo import make_conninfo

from evals.databases import new_database
from helpdeskly.db.storage import open_database, reader_url
from helpdeskly.web.metrics import METRICS_ENDPOINT_VARIABLE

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


@pytest.fixture(scope="session")
def test_database():
    """Make one database for all the tests, never the shop's."""
    with new_database() as url:
        yield url


@pytest.fixture(autouse=True)
def database(test_database, monkeypatch):
    """Give every test the database of the tests, with its tables empty."""
    with psycopg.connect(test_database) as conn:
        tables = conn.execute(
            "SELECT string_agg(quote_ident(tablename), ', ') FROM pg_tables "
            "WHERE schemaname = 'public' AND tablename != 'alembic_version'"
        ).fetchone()[0]
        conn.execute(f"TRUNCATE {tables} RESTART IDENTITY")
        name = conn.info.dbname
    monkeypatch.setenv("HELPDESKLY_DATABASE_URL", test_database)
    monkeypatch.setenv(
        "HELPDESKLY_READER_URL", make_conninfo(reader_url(), dbname=name)
    )
    return test_database


@pytest.fixture(autouse=True)
def work_folder(tmp_path, monkeypatch):
    """Make Claude work in a folder of the test, and not in the home folder."""
    folder = tmp_path / "claude-work"
    monkeypatch.setattr("helpdeskly.agent.conversation.WORK_FOLDER", folder)
    return folder


@pytest.fixture
def api_key(monkeypatch):
    """Set made-up keys, so Helpdeskly gets as far as calling Claude."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", TEST_KEY)
    monkeypatch.setenv("STRIPE_API_KEY", STRIPE_TEST_KEY)


@pytest.fixture
def ticket_key(monkeypatch):
    """Give every ticket the same key, so the tests know its whole request."""
    key = "7f3a91c2"
    monkeypatch.setattr("helpdeskly.agent.ticket_writer.ticket_key", lambda: key)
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


@pytest.fixture
def crowd():
    """The database, with room for many customers at the same moment."""
    with open_database() as db:
        db.resize(20, 20)
        db.wait()
        yield db