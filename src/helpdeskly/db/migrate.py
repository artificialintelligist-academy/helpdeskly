"""Bring the tables of the shop's database up to date."""

from importlib.resources import files

import psycopg
from alembic import command
from alembic.config import Config
from sqlalchemy import NullPool, create_engine, text

from helpdeskly.db.storage import TIMEOUT_SECONDS, Lock, database_url


def migrate(url: str | None = None, revision: str = "head") -> None:
    """Run the migrations that the database does not have yet, all of them or none.

    Alembic keeps in the database which ones it has. It does not expect to run
    twice at once, so whoever comes second waits here for the first to end, and
    then finds nothing to do. It can also stop at an earlier revision.
    """
    # Alembic works through SQLAlchemy, which gets a connection already open.
    conn = psycopg.connect(url or database_url(), connect_timeout=TIMEOUT_SECONDS)
    engine = create_engine(
        "postgresql+psycopg://", creator=lambda: conn, poolclass=NullPool
    )
    with engine.begin() as connection:
        connection.execute(
            text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": Lock.MIGRATIONS}
        )
        config = Config()
        config.set_main_option("script_location", str(files("helpdeskly.db.migrations")))
        config.attributes["connection"] = connection
        command.upgrade(config, revision)