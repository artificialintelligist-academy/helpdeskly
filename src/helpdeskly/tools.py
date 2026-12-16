"""The tools Helpdeskly offers to Claude, and the code that runs them."""

import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from importlib.metadata import version
from typing import Any

from claude_agent_sdk import (
    McpSdkServerConfig,
    SdkMcpTool,
    ToolAnnotations,
    create_sdk_mcp_server,
    tool,
)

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

FIND_ORDER_DESCRIPTION = (
    "Look up one order of the shop by its order number and the email address "
    "the customer used to place it. Use it whenever the customer asks about "
    "an existing order: what it contains, when it was placed, how much it "
    "cost or what its status is. Both values must come from the customer: "
    "never guess them, and ask for the missing one before calling. It "
    "returns the order date, status, products and total, or says that no "
    "order matches, which also happens when the email does not belong to "
    "that order. It does not return shipping or return details: use "
    "track_shipment and check_return for those. It never changes an order."
)

TRACK_SHIPMENT_DESCRIPTION = (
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
)

CHECK_RETURN_DESCRIPTION = (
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
)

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


@dataclass(frozen=True)
class ShopTool:
    """A tool of the shop: what Claude reads about it and the code that runs it."""

    name: str
    description: str
    function: Callable[[sqlite3.Connection, int, str], str]


SHOP_TOOLS = (
    ShopTool("find_order", FIND_ORDER_DESCRIPTION, find_order),
    ShopTool("track_shipment", TRACK_SHIPMENT_DESCRIPTION, track_shipment),
    ShopTool("check_return", CHECK_RETURN_DESCRIPTION, check_return),
)
SERVER_NAME = "shop"
TOOL_PREFIX = f"mcp__{SERVER_NAME}__"
# The full names of the shop's tools, which Claude calls them by.
ALLOWED_TOOLS = [f"{TOOL_PREFIX}{shop_tool.name}" for shop_tool in SHOP_TOOLS]
# The tools only read the shop's database, so Claude may run several at once.
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)

logger = logging.getLogger(__name__)


def shop_server(conn: sqlite3.Connection) -> McpSdkServerConfig:
    """The shop's tools, served to Claude from inside Helpdeskly's own process.

    The Agent SDK offers tools to Claude through MCP servers. This one runs
    in-process, so its tools read the same database connection as the rest
    of Helpdeskly, and Claude calls each one as mcp__shop__<name>.
    """
    return create_sdk_mcp_server(
        name=SERVER_NAME,
        version=version("helpdeskly"),
        tools=[sdk_tool(conn, shop_tool) for shop_tool in SHOP_TOOLS],
    )


def sdk_tool(conn: sqlite3.Connection, shop_tool: ShopTool) -> SdkMcpTool[Any]:
    """A shop tool as the Agent SDK runs it, with its input schema and handler.

    The SDK checks Claude's input against the schema before it calls the
    handler, and answers Claude with an error when it does not match.
    """

    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        return answer_tool_call(conn, shop_tool, args)

    return tool(
        shop_tool.name,
        shop_tool.description,
        ORDER_INPUT_SCHEMA,
        annotations=READ_ONLY,
    )(handler)


def answer_tool_call(
    conn: sqlite3.Connection, shop_tool: ShopTool, args: dict[str, Any]
) -> dict[str, Any]:
    """Run one tool call and answer it, even when the tool fails.

    A failing tool must not end the conversation. Claude gets an error result
    that says what it can and cannot do next, and the details of the failure go
    to the log for the shop's team, never to Claude or the customer. Without
    this, the SDK would send Claude the exception's own message.
    """
    try:
        content = shop_tool.function(conn, args["order_number"], args["email"])
    except Exception:
        logger.exception("Tool %s failed", shop_tool.name)
        return {
            "content": [{"type": "text", "text": tool_failed_message(shop_tool.name)}],
            "is_error": True,
        }
    return {"content": [{"type": "text", "text": content}]}


def tool_failed_message(name: str) -> str:
    """Tell Claude that a tool failed on the shop's side, and what not to do next."""
    return (
        f"{name} could not run because of a problem in the shop's systems. The "
        "problem is not the order number or the email, so do not ask the customer "
        f"for them again, and do not call {name} again in this conversation."
    )


def tool_name(full_name: str) -> str:
    """The name of a shop tool without the prefix Claude calls it by."""
    return full_name.removeprefix(TOOL_PREFIX)