"""The orders of the test shop, Tostadero Norte."""

from datetime import date

from helpdeskly.db.storage import Database
from helpdeskly.shop.orders import (
    Order,
    OrderLine,
    OrderStatus,
    Shipment,
    add_orders,
    count_orders,
)

LUCIA_ADDRESS = "Calle de Alcalá 120, 28009 Madrid"
MARCO_ADDRESS = "Carrer de Mallorca 250, 08008 Barcelona"
TEST_ORDERS = (
    Order(
        number=1042,
        email="lucia.martin@example.com",
        placed_on=date(2026, 12, 8),
        status=OrderStatus.SHIPPED,
        delivery_address=LUCIA_ADDRESS,
        lines=(
            OrderLine("Colombia coffee beans 250 g", 2, 890),
            OrderLine("Manual coffee grinder", 1, 3450),
        ),
        shipment=Shipment("Northline Express", "NLX0428193", date(2026, 12, 9)),
    ),
    Order(
        number=1043,
        email="lucia.martin@example.com",
        placed_on=date(2026, 11, 20),
        status=OrderStatus.DELIVERED,
        delivery_address=LUCIA_ADDRESS,
        lines=(OrderLine("Ethiopia coffee beans 500 g", 1, 1590),),
        shipment=Shipment(
            "Northline Express",
            "NLX0381774",
            shipped_on=date(2026, 11, 21),
            delivered_on=date(2026, 11, 24),
        ),
    ),
    Order(
        number=1044,
        email="marco.rossi@example.com",
        placed_on=date(2026, 12, 11),
        status=OrderStatus.PROCESSING,
        delivery_address=MARCO_ADDRESS,
        lines=(
            OrderLine("Espresso machine", 1, 29900),
            OrderLine("Milk jug 350 ml", 1, 1250),
        ),
    ),
    Order(
        number=1045,
        email="marco.rossi@example.com",
        placed_on=date(2026, 12, 1),
        status=OrderStatus.CANCELLED,
        delivery_address=MARCO_ADDRESS,
        lines=(OrderLine("Decaf coffee beans 250 g", 1, 950),),
    ),
    Order(
        number=1046,
        email="lucia.martin@example.com",
        placed_on=date(2026, 12, 3),
        status=OrderStatus.CANCELLED,
        delivery_address=LUCIA_ADDRESS,
        lines=(OrderLine("Espresso machine", 1, 29900),),
    ),
)


def add_test_orders(db: Database) -> int:
    """Add the test orders to an empty database and say how many were added."""
    if count_orders(db):
        return 0
    add_orders(db, TEST_ORDERS)
    return len(TEST_ORDERS)