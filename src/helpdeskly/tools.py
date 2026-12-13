"""The tools Helpdeskly offers to Claude, and the code that runs them."""

import json
import sqlite3
from collections.abc import Callable
from datetime import date
from typing import Any

from anthropic.types.beta import BetaToolParam

from helpdeskly import storage
from helpdeskly.orders import RETURN_WINDOW_DAYS, format_price, shop_today

ORDER_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "order_number": {
            "type": "integer",
            "description": "The order number, for example 1042.",
        },
        "email": {
            "type": "string",
            "format": "email",
            "description": "The email address used to place the order.",
        },
    },
    "required": ["order_number", "email"],
    "additionalProperties": False,
}

FIND_ORDER_TOOL: BetaToolParam = {
    "name": "find_order",
    "description": (
        "Look up one order of the shop by its order number and the email address "
        "the customer used to place it. Use it whenever the customer asks about "
        "an existing order: what it contains, when it was placed, how much it "
        "cost or what its status is. Both values must come from the customer: "
        "never guess them, and ask for the missing one before calling. It "
        "returns the order date, status, products and total, or says that no "
        "order matches, which also happens when the email does not belong to "
        "that order. It does not return shipping or return details: use "
        "track_shipment and check_return for those. It never changes an order."
    ),
    "input_schema": ORDER_INPUT_SCHEMA,
    "strict": True,
}

TRACK_SHIPMENT_TOOL: BetaToolParam = {
    "name": "track_shipment",
    "description": (
        "Track the delivery of one order by its order number and the email "
        "address the customer used to place it. Use it when the customer asks "
        "where a parcel is, when it was sent, whether it has arrived or for its "
        "tracking number. Both values must come from the customer: never guess "
        "them, and ask for the missing one before calling. It returns the order "
        "status and, once the order has left the shop, the carrier, the tracking "
        "number, the day it was shipped and the day it was delivered, which is "
        "null while the parcel is on its way. The shipment is null when the "
        "order has not been shipped. It says that no order matches when the "
        "number is unknown or the email does not belong to that order. It does "
        "not give an expected delivery date and it does not say whether the "
        "order can be returned: use check_return for that."
    ),
    "input_schema": ORDER_INPUT_SCHEMA,
    "strict": True,
}

CHECK_RETURN_TOOL: BetaToolParam = {
    "name": "check_return",
    "description": (
        "Check whether one order can be returned today under the shop's returns "
        f"policy: an order can be returned up to {RETURN_WINDOW_DAYS} days after "
        "it was delivered. Use it whenever the customer wants to return an "
        "order or a product, or asks how long they have to do it, instead of "
        "working out the dates yourself. Both values must come from the "
        "customer: never guess them, and ask for the missing one before "
        "calling. It returns the return status and the last day to return the "
        "order. The status is open (it can be returned until that day), closed "
        "(that day has passed), not_delivered (the order has not arrived yet, so "
        "there is no last day) or cancelled (there is nothing to return). It "
        "says that no order matches when the number is unknown or the email "
        "does not belong to that order. It only checks the dates: it does not "
        "know whether the products were opened or damaged, and it does not start "
        "a return or give any money back. The returns policy says which products "
        "can be returned."
    ),
    "input_schema": ORDER_INPUT_SCHEMA,
    "strict": True,
}

TOOLS = [FIND_ORDER_TOOL, TRACK_SHIPMENT_TOOL, CHECK_RETURN_TOOL]

NOT_FOUND = json.dumps({"found": False})


def find_order(conn: sqlite3.Connection, order_number: int, email: str) -> str:
    """Describe the order for Claude as JSON, or say that none matches."""
    order = storage.find_order(conn, order_number, email)
    if order is None:
        return NOT_FOUND
    return json.dumps(
        {
            "found": True,
            "order": {
                "number": order.number,
                "placed_on": order.placed_on.isoformat(),
                "status": order.status,
                "lines": [
                    {
                        "product": line.product,
                        "quantity": line.quantity,
                        "unit_price": format_price(line.unit_price_cents),
                    }
                    for line in order.lines
                ],
                "total": format_price(order.total_cents),
            },
        }
    )


def track_shipment(conn: sqlite3.Connection, order_number: int, email: str) -> str:
    """Describe where the order's parcel is as JSON, or say that none matches."""
    order = storage.find_order(conn, order_number, email)
    if order is None:
        return NOT_FOUND
    shipment = order.shipment
    return json.dumps(
        {
            "found": True,
            "order_status": order.status,
            "shipment": None
            if shipment is None
            else {
                "carrier": shipment.carrier,
                "tracking_number": shipment.tracking_number,
                "shipped_on": shipment.shipped_on.isoformat(),
                "delivered_on": shipment.delivered_on.isoformat()
                if shipment.delivered_on
                else None,
            },
        }
    )


def check_return(
    conn: sqlite3.Connection,
    order_number: int,
    email: str,
    today: date | None = None,
) -> str:
    """Say as JSON whether the order can be returned today, or that none matches.

    `today` is only for tests: Claude cannot send it, because the input schema
    does not allow extra properties.
    """
    order = storage.find_order(conn, order_number, email)
    if order is None:
        return NOT_FOUND
    return_by = order.return_by
    return json.dumps(
        {
            "found": True,
            "return": {
                "status": order.return_status(today or shop_today()),
                "return_by": return_by.isoformat() if return_by else None,
            },
        }
    )


TOOL_FUNCTIONS: dict[str, Callable[..., str]] = {
    "find_order": find_order,
    "track_shipment": track_shipment,
    "check_return": check_return,
}


def run_tool(conn: sqlite3.Connection, name: str, tool_input: Any) -> str:
    """Run the tool Claude asked for with the input it gave."""
    return TOOL_FUNCTIONS[name](conn, **tool_input)