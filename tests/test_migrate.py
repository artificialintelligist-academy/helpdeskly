import subprocess
import sys
import time

import psycopg

from evals.databases import empty_database
from helpdeskly.chat.unanswered import take_message
from helpdeskly.cli import main
from helpdeskly.db import storage
from helpdeskly.db.migrate import migrate
from helpdeskly.db.storage import Lock, one_at_a_time
from helpdeskly.shop.orders import count_orders


def test_several_copies_run_the_migrations_one_at_a_time(monkeypatch):
    command = [
        sys.executable,
        "-c",
        "from helpdeskly.db.migrate import migrate; migrate()",
    ]
    with empty_database() as url:
        monkeypatch.setenv("HELPDESKLY_DATABASE_URL", url)
        with psycopg.connect(url) as conn, psycopg.connect(url) as other:
            one_at_a_time(conn, Lock.MIGRATIONS)
            copies = [subprocess.Popen(command) for _ in range(3)]
            wait_until_waiting(other, len(copies))

        # Now the three can go on at the same moment.
        assert [copy.wait(timeout=30) for copy in copies] == [0, 0, 0]

        with storage.open_database(url) as db:
            assert count_orders(db) == 0


def wait_until_waiting(conn, number):
    """Wait until so many programs wait for a lock of this database."""
    deadline = time.monotonic() + 30
    query = (
        "SELECT COUNT(*) FROM pg_locks JOIN pg_database ON pg_database.oid = database "
        "WHERE datname = current_database() AND NOT granted"
    )
    while conn.execute(query).fetchone() != (number,):
        assert time.monotonic() < deadline, "They do not wait for each other"
        time.sleep(0.05)


def test_running_the_migrations_again_keeps_what_there_is(capsys):
    main(["seed"])

    assert main(["migrate"]) == 0

    with storage.open_database() as db:
        assert count_orders(db) == 5


def test_a_command_says_that_the_migrations_are_missing(monkeypatch, capsys):
    with empty_database() as url:
        monkeypatch.setenv("HELPDESKLY_DATABASE_URL", url)

        assert main(["seed"]) == 1

    assert "helpdeskly migrate" in capsys.readouterr().err


def test_a_message_that_waits_is_still_there_after_the_migrations(monkeypatch):
    with empty_database() as url:
        monkeypatch.setenv("HELPDESKLY_DATABASE_URL", url)
        migrate(url, "0001")
        with psycopg.connect(url) as conn:
            conn.execute(
                "INSERT INTO web_messages (session_id, question) VALUES ('one', 'Hi')"
            )
            conn.execute(
                "INSERT INTO web_messages (session_id, question) VALUES ('one', 'Hey')"
            )
            conn.execute("INSERT INTO unanswered_messages VALUES (1, 0), (2, 0)")

        migrate(url)

        with storage.open_database(url) as db:
            assert take_message(db).question == "Hey"
            assert take_message(db) is None