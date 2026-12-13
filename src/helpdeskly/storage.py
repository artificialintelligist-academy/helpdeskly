"""Where Helpdeskly keeps the shop's orders: a SQLite file on this computer."""

import os
import sqlite3
from collections.abc import Iterable
from datetime import date
from pathlib import Path

from helpdeskly.orders import Order, OrderLine, OrderStatus, Shipment, normalize_email

DB_VARIABLE = "HELPDESKLY_DB"
DEFAULT_DB_PATH = Path.home() / ".helpdeskly" / "helpdeskly.db"

STATUSES = ", ".join(f"'{status}'" for status in OrderStatus)
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS orders (
    number INTEGER PRIMARY KEY,
    email TEXT NOT NULL,
    placed_on TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ({STATUSES}))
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
"""


def db_path() -> Path:
    """The database file: HELPDESKLY_DB if it is set, the home folder if not."""
    return Path(os.environ.get(DB_VARIABLE) or DEFAULT_DB_PATH)


def connect() -> sqlite3.Connection:
    """Open the database, creating the file and its tables the first time.

    Close it when done, for example with contextlib.closing: leaving a
    `with conn:` block commits or rolls back, but it does not close.
    """
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, autocommit=False)
    conn.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_FKEY, True)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def add_orders(conn: sqlite3.Connection, orders: Iterable[Order]) -> None:
    """Save the orders with their lines and shipments, all of them or none."""
    with conn:
        for order in orders:
            conn.execute(
                "INSERT INTO orders (number, email, placed_on, status) "
                "VALUES (?, ?, ?, ?)",
                (
                    order.number,
                    normalize_email(order.email),
                    order.placed_on.isoformat(),
                    order.status,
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
        lines=tuple(
            OrderLine(
                product=line["product"],
                quantity=line["quantity"],
                unit_price_cents=line["unit_price_cents"],
            )
            for line in lines
        ),
        shipment=_shipment_from_row(shipment_row),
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


def count_orders(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]