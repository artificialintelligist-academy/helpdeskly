"""The SQLite file with the orders, tickets, conversations, handoffs and measures."""

import os
import sqlite3
from collections.abc import Iterable
from datetime import date
from pathlib import Path

from helpdeskly.orders import Order, OrderLine, OrderStatus, Shipment, normalize_email
from helpdeskly.tickets import Category, Ticket

DB_VARIABLE = "HELPDESKLY_DB"
DEFAULT_DB_PATH = Path.home() / ".helpdeskly" / "helpdeskly.db"

STATUSES = ", ".join(f"'{status}'" for status in OrderStatus)
CATEGORIES = ", ".join(f"'{category}'" for category in Category)
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS orders (
    number INTEGER PRIMARY KEY,
    email TEXT NOT NULL,
    placed_on TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ({STATUSES})),
    delivery_address TEXT NOT NULL CHECK (delivery_address != ''),
    payment_id TEXT UNIQUE,
    approval_request_id TEXT UNIQUE
);

CREATE TABLE IF NOT EXISTS order_lines (
    order_number INTEGER NOT NULL REFERENCES orders (number),
    position INTEGER NOT NULL,
    product TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    unit_price_cents INTEGER NOT NULL CHECK (unit_price_cents >= 0),
    PRIMARY KEY (order_number, position)
);

CREATE TABLE IF NOT EXISTS shipments (
    order_number INTEGER PRIMARY KEY REFERENCES orders (number),
    carrier TEXT NOT NULL,
    tracking_number TEXT NOT NULL,
    shipped_on TEXT NOT NULL,
    delivered_on TEXT CHECK (delivered_on IS NULL OR delivered_on >= shipped_on)
);

CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    question TEXT NOT NULL,
    reply TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN ({CATEGORIES})),
    language TEXT NOT NULL,
    needs_person INTEGER NOT NULL CHECK (needs_person IN (0, 1)),
    summary TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ticket_orders (
    ticket_id INTEGER NOT NULL REFERENCES tickets (id),
    order_number INTEGER NOT NULL,
    PRIMARY KEY (ticket_id, order_number)
);

CREATE TABLE IF NOT EXISTS failed_lookups (
    order_number INTEGER NOT NULL,
    email TEXT NOT NULL,
    failed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (order_number, email)
);

CREATE TABLE IF NOT EXISTS conversation_entries (
    id INTEGER PRIMARY KEY,
    project_key TEXT NOT NULL,
    session_id TEXT NOT NULL,
    subpath TEXT NOT NULL,
    uuid TEXT,
    entry TEXT NOT NULL,
    stored_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (project_key, session_id, subpath, uuid)
);

CREATE TABLE IF NOT EXISTS conversation_states (
    session_id TEXT PRIMARY KEY,
    context_tokens INTEGER NOT NULL,
    policy_sent INTEGER NOT NULL CHECK (policy_sent IN (0, 1))
);

CREATE TABLE IF NOT EXISTS conversation_emails (
    session_id TEXT NOT NULL,
    email TEXT NOT NULL,
    stored_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (session_id, email)
);

CREATE TABLE IF NOT EXISTS web_messages (
    id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    question TEXT NOT NULL,
    reply TEXT,
    stored_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS unanswered_messages (
    message_id INTEGER PRIMARY KEY REFERENCES web_messages (id) ON DELETE CASCADE,
    last_entry_id INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS reply_measures (
    message_id INTEGER PRIMARY KEY REFERENCES web_messages (id) ON DELETE CASCADE,
    microdollars INTEGER NOT NULL,
    first_text_seconds REAL,
    seconds REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS web_tickets (
    session_id TEXT PRIMARY KEY,
    last_message_id INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS handoffs (
    id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    reply_to TEXT NOT NULL,
    order_number INTEGER,
    summary TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    answered_at TEXT
);
"""


def db_path() -> Path:
    """The database file: HELPDESKLY_DB if it is set, the home folder if not."""
    return Path(os.environ.get(DB_VARIABLE) or DEFAULT_DB_PATH)


def folder_of(conn: sqlite3.Connection) -> Path:
    """The folder of the database file that conn has open."""
    return Path(conn.execute("PRAGMA database_list").fetchone()["file"]).parent


def connect(path: Path | None = None) -> sqlite3.Connection:
    """Open the database, creating the file and its tables the first time.

    It opens db_path() unless it is given another file, as the evals do to
    give every trial a database of its own. Close it when done, for example
    with contextlib.closing: leaving a `with conn:` block commits or rolls
    back, but it does not close.
    """
    path = path or db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, autocommit=False)
    conn.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_FKEY, True)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def connect_read_only() -> sqlite3.Connection:
    """Open the database, which must exist, for a program that only reads.

    SQLite itself rejects any change made through this connection, so what
    the program can do does not depend on its code being right.
    """
    uri = f"{db_path().resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, autocommit=False)
    conn.row_factory = sqlite3.Row
    return conn


def add_orders(conn: sqlite3.Connection, orders: Iterable[Order]) -> None:
    """Save the orders with their lines and shipments, all of them or none."""
    with conn:
        for order in orders:
            conn.execute(
                "INSERT INTO orders "
                "(number, email, placed_on, status, delivery_address, payment_id) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    order.number,
                    normalize_email(order.email),
                    order.placed_on.isoformat(),
                    order.status,
                    order.delivery_address,
                    order.payment_id,
                ),
            )
            conn.executemany(
                "INSERT INTO order_lines "
                "(order_number, position, product, quantity, unit_price_cents) "
                "VALUES (?, ?, ?, ?, ?)",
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
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        order.number,
                        order.shipment.carrier,
                        order.shipment.tracking_number,
                        order.shipment.shipped_on.isoformat(),
                        (
                            order.shipment.delivered_on.isoformat()
                            if order.shipment.delivered_on
                            else None
                        ),
                    ),
                )


def get_order(conn: sqlite3.Connection, number: int) -> Order | None:
    """Read one order, its shipment and its lines in the order they were bought."""
    row = conn.execute("SELECT * FROM orders WHERE number = ?", (number,)).fetchone()
    if row is None:
        return None
    lines = conn.execute(
        "SELECT product, quantity, unit_price_cents FROM order_lines "
        "WHERE order_number = ? ORDER BY position",
        (number,),
    )
    shipment_row = conn.execute(
        "SELECT * FROM shipments WHERE order_number = ?", (number,)
    ).fetchone()
    return Order(
        number=row["number"],
        email=row["email"],
        placed_on=date.fromisoformat(row["placed_on"]),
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


def _shipment_from_row(row: sqlite3.Row | None) -> Shipment | None:
    if row is None:
        return None
    return Shipment(
        carrier=row["carrier"],
        tracking_number=row["tracking_number"],
        shipped_on=date.fromisoformat(row["shipped_on"]),
        delivered_on=(
            date.fromisoformat(row["delivered_on"]) if row["delivered_on"] else None
        ),
    )


def find_order(conn: sqlite3.Connection, number: int, email: str) -> Order | None:
    """Return the order only when the email is the one used to place it.

    A wrong email gives the same answer as an unknown order, so nobody can
    learn about someone else's orders by trying numbers.
    """
    order = get_order(conn, number)
    if order is None or order.email != normalize_email(email):
        return None
    return order


def forget_failed_lookups(conn: sqlite3.Connection, hours: int) -> None:
    """Delete the failed lookups older than this many hours."""
    conn.execute(
        "DELETE FROM failed_lookups WHERE failed_at <= datetime('now', ?)",
        (f"-{hours} hours",),
    )


def add_failed_lookup(conn: sqlite3.Connection, number: int, email: str) -> None:
    """Remember that no order matched this number and email, once for each pair."""
    conn.execute(
        "INSERT OR IGNORE INTO failed_lookups (order_number, email) VALUES (?, ?)",
        (number, normalize_email(email)),
    )


def count_failed_lookups(
    conn: sqlite3.Connection, number: int, email: str
) -> tuple[int, int]:
    """Count the failed lookups of this order number, and those of this email."""
    row = conn.execute(
        "SELECT "
        "(SELECT COUNT(*) FROM failed_lookups WHERE order_number = ?) AS of_number, "
        "(SELECT COUNT(*) FROM failed_lookups WHERE email = ?) AS of_email",
        (number, normalize_email(email)),
    ).fetchone()
    return row["of_number"], row["of_email"]


def change_delivery_address(
    conn: sqlite3.Connection, number: int, address: str
) -> None:
    """Send the order to another address from now on."""
    with conn:
        conn.execute(
            "UPDATE orders SET delivery_address = ? WHERE number = ?",
            (address, number),
        )


def orders_without_payment(conn: sqlite3.Connection) -> list[Order]:
    """The orders that have no payment yet, by order number."""
    rows = conn.execute(
        "SELECT number FROM orders WHERE payment_id IS NULL ORDER BY number"
    ).fetchall()
    orders = (get_order(conn, row["number"]) for row in rows)
    return [order for order in orders if order is not None]


def set_payment(conn: sqlite3.Connection, number: int, payment_id: str) -> None:
    """Record the payment the order was paid with."""
    with conn:
        conn.execute(
            "UPDATE orders SET payment_id = ? WHERE number = ?", (payment_id, number)
        )


def set_approval_request(
    conn: sqlite3.Connection, number: int, approval_request_id: str
) -> None:
    """Record the approval request the refund of the order waits for."""
    with conn:
        conn.execute(
            "UPDATE orders SET approval_request_id = ? WHERE number = ?",
            (approval_request_id, number),
        )


def count_orders(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]


def add_ticket(
    conn: sqlite3.Connection, question: str, reply: str, ticket: Ticket
) -> int:
    """Save the ticket of a conversation with its order numbers, and return its id."""
    with conn:
        return insert_ticket(conn, question, reply, ticket)


def insert_ticket(
    conn: sqlite3.Connection, question: str, reply: str, ticket: Ticket
) -> int:
    """Add a ticket inside a transaction of the caller, and return its id.

    The order numbers are not checked against the orders table: a customer can
    ask about a number that does not exist, and the ticket should still say so.
    """
    ticket_id = conn.execute(
        "INSERT INTO tickets "
        "(question, reply, category, language, needs_person, summary) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            question,
            reply,
            ticket.category,
            ticket.language,
            ticket.needs_person,
            ticket.summary,
        ),
    ).lastrowid
    conn.executemany(
        "INSERT INTO ticket_orders (ticket_id, order_number) VALUES (?, ?)",
        [(ticket_id, number) for number in dict.fromkeys(ticket.order_numbers)],
    )
    return ticket_id


def count_tickets(conn: sqlite3.Connection) -> dict[Category, int]:
    """Count the tickets of each category, including the ones with none."""
    counts = dict.fromkeys(Category, 0)
    for row in conn.execute(
        "SELECT category, COUNT(*) AS tickets FROM tickets GROUP BY category"
    ):
        counts[Category(row["category"])] = row["tickets"]
    return counts


def count_tickets_needing_person(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM tickets WHERE needs_person").fetchone()[0]