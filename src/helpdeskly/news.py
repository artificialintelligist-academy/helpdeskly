"""How the copies of the page tell each other that something changed."""

import asyncio
import logging
import threading
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg

from helpdeskly import storage
from helpdeskly.storage import Connection

CHANNEL = "helpdeskly"
# The topic of the line of messages. Each reply has its own, the id of its message.
LINE = "line"
# News can be lost, as when the database restarts, so nobody waits for them
# longer than this before they look for themselves.
LOOK_EVERY_SECONDS = 1

logger = logging.getLogger(__name__)


def tell(conn: Connection, topic: str | int) -> None:
    """Say to every copy of the page that a topic has news, once this is saved."""
    conn.execute("SELECT pg_notify(%s, %s)", (CHANNEL, str(topic)))


class Bell:
    """What someone waits for. It rings when one of their topics has news.

    Whoever waits stops it before they look at the database, and not after, or
    they would miss what changes between the two.
    """

    def __init__(self) -> None:
        self._rung = asyncio.Event()

    def ring(self) -> None:
        self._rung.set()

    def stop(self) -> None:
        self._rung.clear()

    async def wait(self) -> None:
        """Wait until it rings, and no longer than LOOK_EVERY_SECONDS."""
        try:
            async with asyncio.timeout(LOOK_EVERY_SECONDS):
                await self._rung.wait()
        except TimeoutError:
            pass


class News:
    """Hear what every copy of the page tells, this one included.

    The news only say that there is something to look at. What it is, is in the
    database, so nothing is lost with them.
    """

    def __init__(self) -> None:
        self._bells: dict[str, set[Bell]] = defaultdict(set)
        self._stopped = threading.Event()

    @contextmanager
    def about(self, *topics: str | int) -> Iterator[Bell]:
        """Give a bell that rings when any of these topics has news."""
        bell = Bell()
        names = [str(topic) for topic in topics]
        for name in names:
            self._bells[name].add(bell)
        try:
            yield bell
        finally:
            for name in names:
                self._bells[name].discard(bell)
                if not self._bells[name]:
                    del self._bells[name]

    def _ring(self, topic: str) -> None:
        for bell in self._bells.get(topic, ()):
            bell.ring()

    def listen(self, loop: asyncio.AbstractEventLoop) -> None:
        """Ring the bells of the loop until stop, from a thread of its own.

        PostgreSQL tells the news only to a connection that stays open, so this
        one does nothing else.
        """
        while not self._stopped.is_set():
            try:
                with psycopg.connect(
                    storage.database_url(), autocommit=True, **storage.TIMEOUTS
                ) as conn:
                    conn.execute(f"LISTEN {CHANNEL}")
                    while not self._stopped.is_set():
                        for notify in conn.notifies(timeout=0.5):
                            loop.call_soon_threadsafe(self._ring, notify.payload)
            except psycopg.OperationalError as error:
                logger.error("No news from the other copies of the page. %s", error)
                self._stopped.wait(LOOK_EVERY_SECONDS)

    def stop(self) -> None:
        """Tell listen to end, which it does in half a second."""
        self._stopped.set()