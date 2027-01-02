"""New databases for the evals and the tests, so they never touch the shop's."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from helpdeskly.db.migrate import migrate
from helpdeskly.db.storage import database_url


@contextmanager
def empty_database() -> Iterator[str]:
    """Make a database with no tables, give its address and delete it at the end.

    It is in the same PostgreSQL as the shop's database, whose user can make
    others only on this computer (see deploy/postgres).
    """
    shop = database_url()
    name = f"helpdeskly_{uuid.uuid4().hex}"
    with psycopg.connect(shop, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            yield make_conninfo(shop, dbname=name)
        finally:
            # PostgreSQL waits here for the last connections to close.
            conn.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


@contextmanager
def new_database() -> Iterator[str]:
    """Make a database with every table empty, and delete it at the end."""
    with empty_database() as url:
        migrate(url)
        yield url