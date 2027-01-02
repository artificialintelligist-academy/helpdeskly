"""The PostgreSQL database with everything the shop keeps: how to open and share it."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from enum import IntEnum

import psycopg
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

DATABASE_VARIABLE = "HELPDESKLY_DATABASE_URL"
READER_VARIABLE = "HELPDESKLY_READER_URL"
# The database that compose.yaml starts. It opens only from this computer, so
# its password is not a secret.
LOCAL = "only-for-this-computer@127.0.0.1:5432/helpdeskly"
DEFAULT_DATABASE_URL = f"postgresql://helpdeskly:{LOCAL}"
DEFAULT_READER_URL = f"postgresql://helpdeskly_reader:{LOCAL}"
# The page works with the database from one thread, and Stripe's calls and the
# metrics from others.
MAX_CONNECTIONS = 4
# When the database does not answer, a customer is told soon.
TIMEOUT_SECONDS = 5
# The same when the computer of the database is gone without a word. Without
# these, the system would wait for minutes, and the whole page with it.
TIMEOUTS = {
    "connect_timeout": TIMEOUT_SECONDS,
    "tcp_user_timeout": TIMEOUT_SECONDS * 1000,
    "keepalives_idle": TIMEOUT_SECONDS,
    "keepalives_interval": TIMEOUT_SECONDS,
    "keepalives_count": 1,
    # And the other way round: PostgreSQL drops a program that goes silent in the
    # middle of a transaction, or its locks would stop all the others for hours.
    "options": f"-c idle_in_transaction_session_timeout={TIMEOUT_SECONDS}s",
}
# What psycopg raises while the database cannot save anything: it does not answer,
# or it only lets read, as when another computer takes the place of the one that fell.
AWAY = (psycopg.OperationalError, psycopg.errors.ReadOnlySqlTransaction)

type Connection = psycopg.Connection[DictRow]
# The connections of a program to the database, which its threads share. Each
# `with db.connection() as conn:` is a transaction: it is saved at the end, or
# undone when something fails.
type Database = ConnectionPool[Connection]


class Lock(IntEnum):
    """What only one at a time can do. The numbers mean nothing to PostgreSQL."""

    MIGRATIONS = 1
    TIDY = 2
    CONVERSATION_EMAILS = 3
    FAILED_LOOKUPS = 4
    HANDOFFS = 5


def one_at_a_time(conn: Connection, lock: Lock) -> None:
    """Wait until no other transaction holds the lock, and hold it until this one ends.

    PostgreSQL runs transactions at the same time, and one does not see what
    another has not finished. So two that count and then write can both find
    room for one more. Whoever keeps a limit starts its transaction here.
    """
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (lock,))


def database_url() -> str:
    """Where the database is, with the user who can write in it."""
    return os.environ.get(DATABASE_VARIABLE) or DEFAULT_DATABASE_URL


def reader_url() -> str:
    """Where the database is, with the user who can only read it.

    PostgreSQL itself rejects any change this user makes, so what a program
    can do does not depend on its code being right.
    """
    return os.environ.get(READER_VARIABLE) or DEFAULT_READER_URL


@contextmanager
def open_database(url: str | None = None) -> Iterator[Database]:
    """Open the shop's database, or the one at url, and close it at the end.

    A connection dies when the database restarts, so each one is checked before
    it is used, and a dead one is replaced. A pool would also keep trying at
    the start, in silence, so another connection goes first, which says at once
    what is wrong.
    """
    url = url or database_url()
    psycopg.connect(url, connect_timeout=TIMEOUT_SECONDS).close()
    with ConnectionPool(
        url,
        connection_class=psycopg.Connection[DictRow],
        kwargs={"row_factory": dict_row, **TIMEOUTS},
        min_size=1,
        max_size=MAX_CONNECTIONS,
        timeout=TIMEOUT_SECONDS,
        # The longer the database is away, the longer the pool waits between two
        # tries. Giving up soon makes the next customer's request try at once.
        reconnect_timeout=TIMEOUT_SECONDS,
        check=ConnectionPool.check_connection,
    ) as db:
        yield db