import asyncio
import json
from datetime import date
from functools import partial

from fake_stripe import FakeStripe
from fakes import NEW_ADDRESS, fake_shop

from helpdeskly.agent.tools import (
    ALLOWED_TOOLS,
    CHANGE_ADDRESS_INPUT_SCHEMA,
    HAND_OFF_INPUT_SCHEMA,
    HAND_OFF_THE_REFUND,
    ORDER_INPUT_SCHEMA,
    SHOP_TOOLS,
    AddressChange,
    address_change,
    change_delivery_address,
    check_return,
    find_order,
    refund_order,
    sdk_tool,
    track_shipment,
)
from helpdeskly.cli import main
from helpdeskly.db import storage
from helpdeskly.shop.orders import get_order, orders_without_payment, set_payment
from helpdeskly.shop.seed import LUCIA_ADDRESS, MARCO_ADDRESS


def test_claude_gets_exactly_these_tools_and_only_the_ones_that_read_run_alone():
    main(["seed"])

    with storage.open_database() as db:
        shop = fake_shop(db)
        tools = {tool.name: tool for tool in map(partial(sdk_tool, shop), SHOP_TOOLS)}

    assert {name: tool.input_schema for name, tool in tools.items()} == {
        "find_order": ORDER_INPUT_SCHEMA,
        "track_shipment": ORDER_INPUT_SCHEMA,
        "check_return": ORDER_INPUT_SCHEMA,
        "change_delivery_address": CHANGE_ADDRESS_INPUT_SCHEMA,
        "refund_order": ORDER_INPUT_SCHEMA,
        "hand_off_to_team": HAND_OFF_INPUT_SCHEMA,
    }
    assert not ORDER_INPUT_SCHEMA["additionalProperties"]
    assert not CHANGE_ADDRESS_INPUT_SCHEMA["additionalProperties"]
    assert not HAND_OFF_INPUT_SCHEMA["additionalProperties"]
    assert {name: tool.annotations.read_only_hint for name, tool in tools.items()} == {
        "find_order": True,
        "track_shipment": True,
        "check_return": True,
        "change_delivery_address": False,
        "refund_order": False,
        "hand_off_to_team": False,
    }
    assert tools["change_delivery_address"].annotations.destructive_hint
    assert not tools["change_delivery_address"].annotations.open_world_hint
    assert tools["refund_order"].annotations.destructive_hint
    assert tools["refund_order"].annotations.open_world_hint
    assert not tools["hand_off_to_team"].annotations.destructive_hint
    assert ALLOWED_TOOLS == [
        "mcp__shop__find_order",
        "mcp__shop__track_shipment",
        "mcp__shop__check_return",
    ]


def test_find_order_describes_the_order_with_prices_in_euros():
    main(["seed"])

    with storage.open_database() as db:
        result = find_order(fake_shop(db), 1042, "lucia.martin@example.com")

    assert json.loads(result) == {
        "found": True,
        "order": {
            "number": 1042,
            "placed_on": "2026-12-08",
            "status": "shipped",
            "delivery_address": LUCIA_ADDRESS,
            "lines": [
                {
                    "product": "Colombia coffee beans 250 g",
                    "quantity": 2,
                    "unit_price": "8.90 EUR",
                },
                {
                    "product": "Manual coffee grinder",
                    "quantity": 1,
                    "unit_price": "34.50 EUR",
                },
            ],
            "total": "52.30 EUR",
        },
    }


def test_find_order_says_when_no_order_matches():
    main(["seed"])

    with storage.open_database() as db:
        result = find_order(fake_shop(db), 1042, "marco.rossi@example.com")

    assert json.loads(result) == {"found": False}


def test_track_shipment_describes_a_parcel_on_its_way():
    main(["seed"])

    with storage.open_database() as db:
        result = track_shipment(fake_shop(db), 1042, "lucia.martin@example.com")

    assert json.loads(result) == {
        "found": True,
        "order_status": "shipped",
        "shipment": {
            "carrier": "Northline Express",
            "tracking_number": "NLX0428193",
            "shipped_on": "2026-12-09",
            "delivered_on": None,
        },
    }


def test_track_shipment_says_when_the_order_has_not_left_the_shop():
    main(["seed"])

    with storage.open_database() as db:
        result = track_shipment(fake_shop(db), 1044, "marco.rossi@example.com")

    assert json.loads(result) == {
        "found": True,
        "order_status": "processing",
        "shipment": None,
    }


def test_check_return_gives_the_status_and_the_last_day_to_return():
    main(["seed"])

    with storage.open_database() as db:
        result = check_return(
            fake_shop(db), 1043, "lucia.martin@example.com", today=date(2026, 12, 13)
        )

    assert json.loads(result) == {
        "found": True,
        "return": {"status": "open", "return_by": "2026-12-24"},
    }


def test_change_delivery_address_sends_an_order_being_prepared_to_the_new_address():
    main(["seed"])

    with storage.open_database() as db, db.connection() as conn:
        result = change_delivery_address(
            fake_shop(db), 1044, "marco.rossi@example.com", NEW_ADDRESS
        )
        order = get_order(conn, 1044)

    assert json.loads(result) == {
        "found": True,
        "changed": True,
        "delivery_address": NEW_ADDRESS,
    }
    assert order.delivery_address == NEW_ADDRESS


def test_change_delivery_address_leaves_an_order_that_has_left_the_shop():
    main(["seed"])

    with storage.open_database() as db, db.connection() as conn:
        result = change_delivery_address(
            fake_shop(db), 1042, "lucia.martin@example.com", NEW_ADDRESS
        )
        order = get_order(conn, 1042)

    assert json.loads(result) == {
        "found": True,
        "changed": False,
        "order_status": "shipped",
    }
    assert order.delivery_address == LUCIA_ADDRESS


def test_change_delivery_address_says_when_no_order_matches():
    main(["seed"])

    with storage.open_database() as db, db.connection() as conn:
        result = change_delivery_address(
            fake_shop(db), 1044, "lucia.martin@example.com", NEW_ADDRESS
        )
        order = get_order(conn, 1044)

    assert json.loads(result) == {"found": False}
    assert order.delivery_address == MARCO_ADDRESS


def test_only_a_change_the_order_can_make_is_shown_to_the_customer():
    main(["seed"])
    marco = {"order_number": 1044, "email": "marco.rossi@example.com"}

    with storage.open_database() as db:
        changes = [
            address_change(fake_shop(db), {**tool_input, "address": NEW_ADDRESS})
            for tool_input in [
                marco,
                {**marco, "email": "lucia.martin@example.com"},
                {"order_number": 1042, "email": "lucia.martin@example.com"},
            ]
        ] + [
            address_change(fake_shop(db), tool_input)
            for tool_input in [
                {**marco, "street": NEW_ADDRESS},
                {**marco, "address": MARCO_ADDRESS},
            ]
        ]

    assert changes == [
        AddressChange(1044, MARCO_ADDRESS, NEW_ADDRESS),
        None,
        None,
        None,
        None,
    ]


def paid_shop(conn, stripe):
    """The test shop with every order paid in the fake Stripe."""
    for order in orders_without_payment(conn):
        set_payment(conn, order.number, stripe.add_payment(order.total_cents))
    return fake_shop(conn, stripe)


def test_refund_order_refunds_a_cancelled_order():
    main(["seed"])
    stripe = FakeStripe()

    with storage.open_database() as db:
        result = asyncio.run(
            refund_order(paid_shop(db, stripe), 1045, "marco.rossi@example.com")
        )

    assert json.loads(result) == {
        "found": True,
        "order_status": "cancelled",
        "refund": {"status": "refunded", "amount": "9.50 EUR"},
    }
    assert [request.path for request in stripe.requests] == [
        "/v1/payment_intents/pi_test_4",
        "/v1/refunds",
    ]


def test_refund_order_remembers_the_approval_request_and_says_it_was_rejected():
    main(["seed"])
    stripe = FakeStripe()
    stripe.approval_required = True

    with storage.open_database() as db:
        shop = paid_shop(db, stripe)
        first = asyncio.run(refund_order(shop, 1046, "lucia.martin@example.com"))
        stripe.review("apreq_test_1", "rejected")
        second = asyncio.run(refund_order(shop, 1046, "lucia.martin@example.com"))

    assert [json.loads(result) for result in (first, second)] == [
        {
            "found": True,
            "order_status": "cancelled",
            "refund": {"status": status, "amount": "299.00 EUR"},
            "next_step": HAND_OFF_THE_REFUND,
        }
        for status in ("pending_approval", "rejected")
    ]


def test_refund_order_refunds_nothing_when_the_order_is_not_cancelled():
    main(["seed"])
    stripe = FakeStripe()

    with storage.open_database() as db:
        result = asyncio.run(
            refund_order(paid_shop(db, stripe), 1044, "marco.rossi@example.com")
        )

    assert json.loads(result) == {
        "found": True,
        "order_status": "processing",
        "refund": None,
        "next_step": HAND_OFF_THE_REFUND,
    }
    assert stripe.requests == []


def test_refund_order_says_when_no_order_matches():
    main(["seed"])
    stripe = FakeStripe()

    with storage.open_database() as db:
        result = asyncio.run(
            refund_order(paid_shop(db, stripe), 1045, "lucia.martin@example.com")
        )

    assert json.loads(result) == {"found": False}
    assert stripe.requests == []