"""The tools Helpdeskly offers to Claude, and the code that runs them."""

import json
import sqlite3
from collections.abc import Callable
from typing import Any

from anthropic.types.beta import BetaToolParam

from helpdeskly import storage
from helpdeskly.orders import format_price

FIND_ORDER_TOOL: BetaToolParam = {
    "name": "find_order",
    "description": (
        "Look up one order of the shop by its order number and the email address "
        "the customer used to place it. Use it whenever the customer asks about "
        "an existing order: where it is, what it contains, when it was placed or "
        "how much it cost. Both values must come from the customer: never guess "
        "them, and ask for the missing one before calling. It returns the order "
        "date, status, products and total, or says that no order matches, which "
        "also happens when the email does not belong to that order. It does not "
        "return tracking details and it never changes an order."
    ),
    "input_schema": {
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
    },
    "strict": True,
}

TOOLS = [FIND_ORDER_TOOL]


def find_order(conn: sqlite3.Connection, order_number: int, email: str) -> str:
    """Describe the order for Claude as JSON, or say that none matches."""
    order = storage.find_order(conn, order_number, email)
    if order is None:
        return json.dumps({"found": False})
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


TOOL_FUNCTIONS: dict[str, Callable[..., str]] = {"find_order": find_order}


def run_tool(conn: sqlite3.Connection, name: str, tool_input: Any) -> str:
    """Run the tool Claude asked for with the input it gave."""
    return TOOL_FUNCTIONS[name](conn, **tool_input)