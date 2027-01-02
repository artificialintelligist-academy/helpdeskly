"""What an order of the shop is, and the shop's rules about it."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from psycopg.rows import DictRow

from helpdeskly.db.storage import Connection, Database

SHOP_TIME_ZONE = ZoneInfo("Europe/Madrid")
RETURN_WINDOW_DAYS = 30


class OrderStatus(StrEnum):
    PROCESSING = "processing"
    SHIPPED = "shipped"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"


class ReturnStatus(StrEnum):
    OPEN = "open"
    CLOSED = "closed"
    NOT_DELIVERED = "not_delivered"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class OrderLine:
    product: str
    quantity: int
    unit_price_cents: int


@dataclass(frozen=True)
class Shipment:
    carrier: str
    tracking_number: str
    shipped_on: date
    delivered_on: date | None = None


@dataclass(frozen=True)
class Order:
    number: int
    email: str
    placed_on: date
    status: OrderStatus
    delivery_address: str
    lines: tuple[OrderLine, ...]
    shipment: Shipment | None = None
    # The id of the customer's payment in Stripe, once the order is paid.
    payment_id: str | None = None
    # The id of the approval request in Stripe, once a refund had to wait for one.
    approval_request_id: str | None = None

    @property
    def total_cents(self) -> int:
        return sum(line.quantity * line.unit_price_cents for line in self.lines)

    @property
    def return_by(self) -> date | None:
        """The last day to return the order: RETURN_WINDOW_DAYS after delivery."""
        if self.shipment is None or self.shipment.delivered_on is None:
            return None
        return self.shipment.delivered_on + timedelta(days=RETURN_WINDOW_DAYS)

    @property
    def can_change_delivery_address(self) -> bool:
        """Tell whether the order can still go to another address.

        Only an order the shop is still preparing can: once it has been
        shipped, the parcel is with the carrier.
        """
        return self.status == OrderStatus.PROCESSING

    @property
    def can_be_refunded(self) -> bool:
        """Tell whether Helpdeskly may give the customer their money back.

        Only a cancelled order can be refunded without a person of the team:
        the customer paid for products the shop will never send. Any other
        refund depends on what happened to the products.
        """
        return self.status == OrderStatus.CANCELLED

    def return_status(self, today: date) -> ReturnStatus:
        """Tell whether the order can be returned today, and if not, why."""
        if self.status == OrderStatus.CANCELLED:
            return ReturnStatus.CANCELLED
        if self.return_by is None:
            return ReturnStatus.NOT_DELIVERED
        if today <= self.return_by:
            return ReturnStatus.OPEN
        return ReturnStatus.CLOSED


def shop_today() -> date:
    """Today's date where the shop is, whatever the time zone of the computer."""
    return datetime.now(SHOP_TIME_ZONE).date()


def format_price(cents: int) -> str:
    """Write an amount of the shop's money the way customers read it: 52.30 EUR."""
    return f"{cents // 100}.{cents % 100:02d} EUR"


def normalize_email(email: str) -> str:
    """Write an email the way shops compare it: without case or surrounding spaces."""
    return email.strip().casefold()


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