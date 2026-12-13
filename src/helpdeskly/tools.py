"""The tools Helpdeskly offers to Claude."""

from anthropic.types.beta import BetaToolParam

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