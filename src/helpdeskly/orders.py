"""What an order of the shop is, and the shop's rules about it."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

SHOP_TIME_ZONE = ZoneInfo("Europe/Madrid")
RETURN_WINDOW_DAYS = 30
# Christmas presents: orders delivered in December can be returned until this day.
CHRISTMAS_RETURN_MONTH = 1
CHRISTMAS_RETURN_DAY = 15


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
        delivered_on = self.shipment.delivered_on
        if delivered_on.month == 12:
            return date(
                delivered_on.year + 1, CHRISTMAS_RETURN_MONTH, CHRISTMAS_RETURN_DAY
            )
        return delivered_on + timedelta(days=RETURN_WINDOW_DAYS)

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