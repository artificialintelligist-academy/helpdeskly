"""The PostgreSQL database with everything the shop keeps, and its orders and tickets."""

import os
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from enum import IntEnum

import psycopg
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

from helpdeskly.orders import Order, OrderLine, OrderStatus, Shipment, normalize_email
from helpdeskly.tickets import Category, Ticket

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


def add_orders(db: Database, orders: Iterable[Order]) -> None:
    """Save the orders with their lines and shipments, all of them or none."""
    with db.connection() as conn, conn.cursor() as cursor:
        for order in orders:
            conn.execute(
                "INSERT INTO orders "
                "(number, email, placed_on, status, delivery_address, payment_id) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (
                    order.number,
                    normalize_email(order.email),
                    order.placed_on,
                    order.status,
                    order.delivery_address,
                    order.payment_id,
                ),
            )
            cursor.executemany(
                "INSERT INTO order_lines "
                "(order_number, position, product, quantity, unit_price_cents) "
                "VALUES (%s, %s, %s, %s, %s)",
                [
                    (
                        order.number,
                        position,
                        line.product,
                        line.quantity,
                        line.unit_price_cents,
                    )
                    for position, line in enumerate(order.lines, start=1)
                ],
            )
            if order.shipment is not None:
                conn.execute(
                    "INSERT INTO shipments "
                    "(order_number, carrier, tracking_number, shipped_on, delivered_on) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (
                        order.number,
                        order.shipment.carrier,
                        order.shipment.tracking_number,
                        order.shipment.shipped_on,
                        order.shipment.delivered_on,
                    ),
                )


def get_order(conn: Connection, number: int) -> Order | None:
    """Read one order, its shipment and its lines in the order they were bought."""
    row = conn.execute("SELECT * FROM orders WHERE number = %s", (number,)).fetchone()
    if row is None:
        return None
    lines = conn.execute(
        "SELECT product, quantity, unit_price_cents FROM order_lines "
        "WHERE order_number = %s ORDER BY position",
        (number,),
    )
    shipment_row = conn.execute(
        "SELECT * FROM shipments WHERE order_number = %s", (number,)
    ).fetchone()
    return Order(
        number=row["number"],
        email=row["email"],
        placed_on=row["placed_on"],
        status=OrderStatus(row["status"]),
        delivery_address=row["delivery_address"],
        lines=tuple(
            OrderLine(
                product=line["product"],
                quantity=line["quantity"],
                unit_price_cents=line["unit_price_cents"],
            )
            for line in lines
        ),
        shipment=_shipment_from_row(shipment_row),
        payment_id=row["payment_id"],
        approval_request_id=row["approval_request_id"],
    )


def _shipment_from_row(row: DictRow | None) -> Shipment | None:
    if row is None:
        return None
    return Shipment(
        carrier=row["carrier"],
        tracking_number=row["tracking_number"],
        shipped_on=row["shipped_on"],
        delivered_on=row["delivered_on"],
    )


def find_order(conn: Connection, number: int, email: str) -> Order | None:
    """Return the order only when the email is the one used to place it.

    A wrong email gives the same answer as an unknown order, so nobody can
    learn about someone else's orders by trying numbers.
    """
    order = get_order(conn, number)
    if order is None or order.email != normalize_email(email):
        return None
    return order


def forget_failed_lookups(conn: Connection, hours: int) -> None:
    """Delete the failed lookups older than this many hours."""
    conn.execute(
        "DELETE FROM failed_lookups "
        "WHERE failed_at <= now() - make_interval(hours => %s)",
        (hours,),
    )


def add_failed_lookup(conn: Connection, number: int, email: str) -> None:
    """Remember that no order matched this number and email, once for each pair."""
    conn.execute(
        "INSERT INTO failed_lookups (order_number, email) VALUES (%s, %s) "
        "ON CONFLICT DO NOTHING",
        (number, normalize_email(email)),
    )


def count_failed_lookups(conn: Connection, number: int, email: str) -> tuple[int, int]:
    """Count the failed lookups of this order number, and those of this email."""
    row = conn.execute(
        "SELECT "
        "(SELECT COUNT(*) FROM failed_lookups WHERE order_number = %s) AS of_number, "
        "(SELECT COUNT(*) FROM failed_lookups WHERE email = %s) AS of_email",
        (number, normalize_email(email)),
    ).fetchone()
    return row["of_number"], row["of_email"]


def change_delivery_address(db: Database, number: int, address: str) -> None:
    """Send the order to another address from now on."""
    with db.connection() as conn:
        conn.execute(
            "UPDATE orders SET delivery_address = %s WHERE number = %s",
            (address, number),
        )


def orders_without_payment(db: Database) -> list[Order]:
    """The orders that have no payment yet, by order number."""
    with db.connection() as conn:
        rows = conn.execute(
            "SELECT number FROM orders WHERE payment_id IS NULL ORDER BY number"
        ).fetchall()
        orders = [get_order(conn, row["number"]) for row in rows]
    return [order for order in orders if order is not None]


def set_payment(db: Database, number: int, payment_id: str) -> None:
    """Record the payment the order was paid with."""
    with db.connection() as conn:
        conn.execute(
            "UPDATE orders SET payment_id = %s WHERE number = %s", (payment_id, number)
        )


def set_approval_request(db: Database, number: int, approval_request_id: str) -> None:
    """Record the approval request the refund of the order waits for."""
    with db.connection() as conn:
        conn.execute(
            "UPDATE orders SET approval_request_id = %s WHERE number = %s",
            (approval_request_id, number),
        )


def count_orders(db: Database) -> int:
    with db.connection() as conn:
        return conn.execute("SELECT COUNT(*) AS orders FROM orders").fetchone()[
            "orders"
        ]


def add_ticket(db: Database, question: str, reply: str, ticket: Ticket) -> int:
    """Save the ticket of a conversation with its order numbers, and return its id."""
    with db.connection() as conn:
        return insert_ticket(conn, question, reply, ticket)


def insert_ticket(conn: Connection, question: str, reply: str, ticket: Ticket) -> int:
    """Add a ticket inside a transaction of the caller, and return its id.

    The order numbers are not checked against the orders table: a customer can
    ask about a number that does not exist, and the ticket should still say so.
    """
    ticket_id = conn.execute(
        "INSERT INTO tickets "
        "(question, reply, category, language, needs_person, summary) "
        "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (
            question,
            reply,
            ticket.category,
            ticket.language,
            ticket.needs_person,
            ticket.summary,
        ),
    ).fetchone()["id"]
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO ticket_orders (ticket_id, order_number) VALUES (%s, %s)",
            [(ticket_id, number) for number in dict.fromkeys(ticket.order_numbers)],
        )
    return ticket_id


def count_tickets(db: Database) -> dict[Category, int]:
    """Count the tickets of each category, including the ones with none."""
    counts = dict.fromkeys(Category, 0)
    with db.connection() as conn:
        for row in conn.execute(
            "SELECT category, COUNT(*) AS tickets FROM tickets GROUP BY category"
        ):
            counts[Category(row["category"])] = row["tickets"]
    return counts


def count_tickets_needing_person(db: Database) -> int:
    with db.connection() as conn:
        return conn.execute(
            "SELECT COUNT(*) AS tickets FROM tickets WHERE needs_person"
        ).fetchone()["tickets"]