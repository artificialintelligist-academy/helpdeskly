"""The tools Helpdeskly offers to Claude, and the code that runs them."""

import asyncio
import inspect
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable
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
from jsonschema import Draft202012Validator

from helpdeskly import storage
from helpdeskly.guards import (
    TooManyFailedLookups,
    find_customer_order,
    too_many_failed_lookups_message,
)
from helpdeskly.handoffs import TooManyOpenHandoffs, hand_off
from helpdeskly.orders import RETURN_WINDOW_DAYS, Order, format_price, shop_today
from helpdeskly.payments import Payments, RefundStatus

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

CHANGE_ADDRESS_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        **ORDER_INPUT_SCHEMA["properties"],
        "address": {
            "type": "string",
            "minLength": 1,
            "description": (
                "The full new delivery address, as the customer wrote it, for "
                "example Calle Mayor 5, 28013 Madrid."
            ),
        },
    },
    "required": ["order_number", "email", "address"],
    "additionalProperties": False,
}

HAND_OFF_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "reply_to": {
            "type": "string",
            "pattern": r"^[^@\s]+@[^@\s]+\.[^@\s]+$",
            "description": "The email address the customer wants the answer at.",
        },
        "summary": {
            "type": "string",
            "minLength": 1,
            "maxLength": 1000,
            "description": (
                "What the person must know to answer, in English, in one to "
                "three sentences: what the customer wants, what you found and "
                "what you told them."
            ),
        },
        "order_number": {
            "type": "integer",
            "description": (
                "The order the question is about, for example 1042. Leave it "
                "out when it is about no order."
            ),
        },
    },
    "required": ["reply_to", "summary"],
    "additionalProperties": False,
}

FIND_ORDER_DESCRIPTION = (
    "Look up one order of the shop by its order number and the email address "
    "the customer used to place it. Use it whenever the customer asks about "
    "an existing order: what it contains, when it was placed, how much it "
    "cost or what its status is. Both values must come from the customer: "
    "never guess them, and ask for the missing one before calling. It "
    "returns the order date, status, delivery address, products and total, "
    "or says that no order matches, which also happens when the email does "
    "not belong to that order. It does not return shipping or return "
    "details: use track_shipment and check_return for those. It never "
    "changes an order."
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

CHANGE_DELIVERY_ADDRESS_DESCRIPTION = (
    "Send one order to another delivery address, by its order number and the "
    "email address the customer used to place it. Use it only when the "
    "customer asks to send that order to another address and gives the full "
    "new address: never because the customer only mentions an address, a "
    "move or a trip. All three values must come from the customer: never "
    "guess them. Only an order the shop is still preparing can change its "
    "address. Before the change is made, the shop shows the customer the old "
    "and the new address and asks them to confirm. It returns whether the "
    "address was changed and, when it was not because the order has left the "
    "shop, the order status. It says that no order matches when the number "
    "is unknown or the email does not belong to that order."
)

REFUND_ORDER_DESCRIPTION = (
    "Give the customer back the money they paid for one cancelled order, by "
    "its order number and the email address the customer used to place it. "
    "Use it only when the customer asks for their money back, or asks about a "
    "refund they asked for before: calling it again never refunds twice, and "
    "it returns how that refund is going now. Both values "
    "must come from the customer: never guess them, and ask for the missing "
    "one before calling. It refunds the whole order to the card the customer "
    "paid with, once. It returns the order status and the refund, with its "
    "amount and status: refunded (the refund is made), pending_approval (a "
    "person of the team has to approve it before it is made), rejected (a "
    "person of the team decided not to make it) or "
    "already_refunded (the order had been refunded before). When the order "
    "is not cancelled, it refunds nothing and the refund is null. It says "
    "that no order matches when the number is unknown or the email does not "
    "belong to that order. It does not say when the money will reach the "
    "customer's account."
)

HAND_OFF_TO_TEAM_DESCRIPTION = (
    "Hand a question off to a person of the shop's team, who will answer the "
    "customer by email. Use it when the other tools and the returns policy "
    "cannot settle what the customer asks for, and whenever the customer asks "
    "for a person. The email address to reply to must come from the customer: "
    "never guess it, and ask for it before calling when they have not given "
    "one. The team sees the summary, the order number and the email address, "
    "and must be able to answer without asking the customer again. Calling it "
    "again in the same conversation about the same order, or again without an "
    "order, replaces what the team had, so the new summary must cover "
    "everything still open. It returns that the question was handed off. It "
    "does not say when the person will reply, and it changes no order."
)

NOT_FOUND = json.dumps({"found": False})
HANDED_OFF = json.dumps({"handed_off": True})
# What Claude reads with every refund that was not made, right before it replies.
HAND_OFF_THE_REFUND = (
    "Call hand_off_to_team before you reply, so that a person of the team gets "
    "this request."
)
# What Claude reads when the team has too many open questions of one customer.
TOO_MANY_OPEN_HANDOFFS = (
    "The team did not get this question, because it already has several from "
    "this customer that nobody has answered yet. Do not call hand_off_to_team "
    "again about it. Tell the customer that a person from the team will answer "
    "the earlier questions by email, that this one did not reach the team, and "
    "that they can write again about it once they have those answers."
)


# Finds an order by its number and the email used to place it.
type FindOrder = Callable[[sqlite3.Connection, int, str], Order | None]
# Gets the name of a tool that failed, to count it.
type ToolFailed = Callable[[str], None]


def count_nothing(name: str) -> None:
    """Leave the failure only in the log."""


@dataclass(frozen=True)
class Shop:
    """What the shop's tools work with: the database, the payments and the lookup.

    Every tool finds its order with look_up. Unless told otherwise, whoever
    asks is a customer, so the limit of failed lookups applies. conversation
    is the id of the customer's conversation, for what is handed off from it.
    The team's assistants have none, and hand nothing off. When a tool fails,
    tool_failed gets its name.
    """

    conn: sqlite3.Connection
    payments: Payments
    conversation: str | None = None
    look_up: FindOrder = find_customer_order
    tool_failed: ToolFailed = count_nothing


def find_order(shop: Shop, order_number: int, email: str) -> str:
    """Describe the order for Claude as JSON, or say that none matches."""
    order = shop.look_up(shop.conn, order_number, email)
    if order is None:
        return NOT_FOUND
    return json.dumps(
        {
            "found": True,
            "order": {
                "number": order.number,
                "placed_on": order.placed_on.isoformat(),
                "status": order.status,
                "delivery_address": order.delivery_address,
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


def track_shipment(shop: Shop, order_number: int, email: str) -> str:
    """Describe where the order's parcel is as JSON, or say that none matches."""
    order = shop.look_up(shop.conn, order_number, email)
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
    shop: Shop,
    order_number: int,
    email: str,
    today: date | None = None,
) -> str:
    """Say as JSON whether the order can be returned today, or that none matches.

    `today` is only for tests: Claude cannot send it, because the input schema
    does not allow extra properties.
    """
    order = shop.look_up(shop.conn, order_number, email)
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
class AddressChange:
    """A change of delivery address that the customer has to confirm."""

    order_number: int
    old_address: str
    new_address: str


def address_change(shop: Shop, tool_input: dict[str, Any]) -> AddressChange | None:
    """The change Claude asks for, or None when there is nothing to confirm.

    There is nothing to confirm when the input does not match the tool's
    schema, because the SDK rejects it before the tool runs, when no order
    matches, when too many lookups have failed and when the order can no
    longer change its address: the tool itself tells Claude why, and the
    customer sees nothing about an order that is not theirs. Nor is there
    when the order already goes to that address, as when a reply that had
    changed it is written again.
    """
    if not Draft202012Validator(CHANGE_ADDRESS_INPUT_SCHEMA).is_valid(tool_input):
        return None
    try:
        order = shop.look_up(
            shop.conn, tool_input["order_number"], tool_input["email"]
        )
    except TooManyFailedLookups:
        return None
    if order is None or not order.can_change_delivery_address:
        return None
    if order.delivery_address == tool_input["address"]:
        return None
    return AddressChange(order.number, order.delivery_address, tool_input["address"])


def change_delivery_address(
    shop: Shop, order_number: int, email: str, address: str
) -> str:
    """Send the order to the new address and say as JSON whether it was changed."""
    order = shop.look_up(shop.conn, order_number, email)
    if order is None:
        return NOT_FOUND
    if not order.can_change_delivery_address:
        return json.dumps(
            {"found": True, "changed": False, "order_status": order.status}
        )
    storage.change_delivery_address(shop.conn, order.number, address)
    return json.dumps({"found": True, "changed": True, "delivery_address": address})


async def refund_order(shop: Shop, order_number: int, email: str) -> str:
    """Refund a cancelled order and say as JSON what became of the refund.

    A refund that was not made needs a person, so the result says what to do
    next: Claude reads it right before it writes the reply. Stripe is asked in
    a thread of its own, so the other customers do not wait for its answer.
    """
    order = shop.look_up(shop.conn, order_number, email)
    if order is None:
        return NOT_FOUND
    if not order.can_be_refunded:
        return json.dumps(
            {
                "found": True,
                "order_status": order.status,
                "refund": None,
                "next_step": HAND_OFF_THE_REFUND,
            }
        )
    refund = await asyncio.to_thread(shop.payments.refund, order)
    if refund.approval_request_id is not None:
        storage.set_approval_request(
            shop.conn, order.number, refund.approval_request_id
        )
    answer: dict[str, Any] = {
        "found": True,
        "order_status": order.status,
        "refund": {
            "status": refund.status,
            "amount": format_price(refund.amount_cents),
        },
    }
    if refund.status in (RefundStatus.PENDING_APPROVAL, RefundStatus.REJECTED):
        answer["next_step"] = HAND_OFF_THE_REFUND
    return json.dumps(answer)


def hand_off_to_team(
    shop: Shop, reply_to: str, summary: str, order_number: int | None = None
) -> str:
    """Leave the question for the team and say as JSON that it was handed off.

    The order is not looked up here: a customer who gave a wrong email also
    needs an answer. The team sees whether the two match.
    """
    if shop.conversation is None:
        raise ValueError("Only a customer's conversation can be handed off.")
    hand_off(shop.conn, shop.conversation, reply_to, order_number, summary)
    return HANDED_OFF


SERVER_NAME = "shop"
TOOL_PREFIX = f"mcp__{SERVER_NAME}__"
# The tools that only read the shop's database: Claude may run several at once.
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
# A tool that changes an order: running it twice with the same input is safe,
# but it replaces what the order had.
CHANGES_AN_ORDER = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False
)
# A tool that moves money in Stripe, outside the shop's database: running it
# twice with the same input refunds once.
MOVES_MONEY = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True
)

# A tool that only leaves a note for the shop's team: it changes no order.
TELLS_THE_TEAM = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
)


@dataclass(frozen=True)
class ShopTool:
    """A tool of the shop: what Claude reads about it and the code that runs it.

    The function gets the shop and Claude's input, which the schema allows
    no other property in. One that waits for another service is async. The
    annotations tell Claude Code whether the tool only reads or changes
    something.
    """

    name: str
    description: str
    function: Callable[..., str | Awaitable[str]]
    input_schema: dict[str, Any]
    annotations: ToolAnnotations

    @property
    def full_name(self) -> str:
        """The name Claude calls the tool by."""
        return f"{TOOL_PREFIX}{self.name}"

    @property
    def read_only(self) -> bool:
        return bool(self.annotations.read_only_hint)


CHANGE_ADDRESS_TOOL = ShopTool(
    "change_delivery_address",
    CHANGE_DELIVERY_ADDRESS_DESCRIPTION,
    change_delivery_address,
    CHANGE_ADDRESS_INPUT_SCHEMA,
    CHANGES_AN_ORDER,
)
REFUND_TOOL = ShopTool(
    "refund_order",
    REFUND_ORDER_DESCRIPTION,
    refund_order,
    ORDER_INPUT_SCHEMA,
    MOVES_MONEY,
)
HAND_OFF_TOOL = ShopTool(
    "hand_off_to_team",
    HAND_OFF_TO_TEAM_DESCRIPTION,
    hand_off_to_team,
    HAND_OFF_INPUT_SCHEMA,
    TELLS_THE_TEAM,
)
SHOP_TOOLS = (
    ShopTool(
        "find_order",
        FIND_ORDER_DESCRIPTION,
        find_order,
        ORDER_INPUT_SCHEMA,
        READ_ONLY,
    ),
    ShopTool(
        "track_shipment",
        TRACK_SHIPMENT_DESCRIPTION,
        track_shipment,
        ORDER_INPUT_SCHEMA,
        READ_ONLY,
    ),
    ShopTool(
        "check_return",
        CHECK_RETURN_DESCRIPTION,
        check_return,
        ORDER_INPUT_SCHEMA,
        READ_ONLY,
    ),
    CHANGE_ADDRESS_TOOL,
    REFUND_TOOL,
    HAND_OFF_TOOL,
)
# Only the tools that read run without asking: any tool that changes
# something goes through the shop's permission check first.
ALLOWED_TOOLS = [
    shop_tool.full_name for shop_tool in SHOP_TOOLS if shop_tool.read_only
]

logger = logging.getLogger(__name__)


def shop_server(shop: Shop) -> McpSdkServerConfig:
    """The shop's tools, served to Claude from inside Helpdeskly's own process.

    The Agent SDK offers tools to Claude through MCP servers. This one runs
    in-process, so its tools read the same database connection as the rest
    of Helpdeskly, and Claude calls each one as mcp__shop__<name>.
    """
    return create_sdk_mcp_server(
        name=SERVER_NAME,
        version=version("helpdeskly"),
        tools=[sdk_tool(shop, shop_tool) for shop_tool in SHOP_TOOLS],
    )


def sdk_tool(shop: Shop, shop_tool: ShopTool) -> SdkMcpTool[Any]:
    """A shop tool as the Agent SDK runs it, with its input schema and handler.

    The SDK checks Claude's input against the schema before it calls the
    handler, and answers Claude with an error when it does not match.
    """

    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        return await answer_tool_call(shop, shop_tool, args)

    return tool(
        shop_tool.name,
        shop_tool.description,
        shop_tool.input_schema,
        annotations=shop_tool.annotations,
    )(handler)


async def answer_tool_call(
    shop: Shop, shop_tool: ShopTool, args: dict[str, Any]
) -> dict[str, Any]:
    """Run one tool call and answer it, even when the tool fails.

    A failing tool must not end the conversation. Claude gets an error result
    that says what it can and cannot do next, and the details of the failure go
    to the log for the shop's team, never to Claude or the customer. Without
    this, the SDK would send Claude the exception's own message. A lookup the
    shop refuses is answered as an error too, with its own message, and so is
    a handoff when the team has too many of the same customer.
    """
    try:
        content = shop_tool.function(shop, **args)
        if inspect.isawaitable(content):
            content = await content
    except TooManyFailedLookups:
        return tool_error(too_many_failed_lookups_message())
    except TooManyOpenHandoffs:
        return tool_error(TOO_MANY_OPEN_HANDOFFS)
    except Exception:
        logger.exception("Tool %s failed", shop_tool.name)
        shop.tool_failed(shop_tool.name)
        return tool_error(tool_failed_message(shop_tool.name))
    return {"content": [{"type": "text", "text": content}]}


def tool_error(message: str) -> dict[str, Any]:
    """An error result, which tells Claude what it can and cannot do next."""
    return {"content": [{"type": "text", "text": message}], "is_error": True}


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