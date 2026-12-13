"""What an order of the shop is."""

from dataclasses import dataclass
from datetime import date
from enum import StrEnum


class OrderStatus(StrEnum):
    PROCESSING = "processing"
    SHIPPED = "shipped"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class OrderLine:
    product: str
    quantity: int
    unit_price_cents: int


@dataclass(frozen=True)
class Order:
    number: int
    email: str
    placed_on: date
    status: OrderStatus
    lines: tuple[OrderLine, ...]

    @property
    def total_cents(self) -> int:
        return sum(line.quantity * line.unit_price_cents for line in self.lines)


def format_price(cents: int) -> str:
    """Write an amount of the shop's money the way customers read it: 52.30 EUR."""
    return f"{cents // 100}.{cents % 100:02d} EUR"


def normalize_email(email: str) -> str:
    """Write an email the way shops compare it: without case or surrounding spaces."""
    return email.strip().casefold()