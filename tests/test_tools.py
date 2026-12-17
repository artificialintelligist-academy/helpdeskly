import json
from contextlib import closing
from datetime import date
from functools import partial

from fakes import NEW_ADDRESS

from helpdeskly import storage
from helpdeskly.cli import main
from helpdeskly.seed import LUCIA_ADDRESS, MARCO_ADDRESS
from helpdeskly.tools import (
    ALLOWED_TOOLS,
    CHANGE_ADDRESS_INPUT_SCHEMA,
    ORDER_INPUT_SCHEMA,
    SHOP_TOOLS,
    AddressChange,
    address_change,
    change_delivery_address,
    check_return,
    find_order,
    sdk_tool,
    track_shipment,
)


def test_claude_gets_exactly_these_tools_and_only_the_ones_that_read_run_alone():
    main(["seed"])

    with closing(storage.connect()) as conn:
        tools = {tool.name: tool for tool in map(partial(sdk_tool, conn), SHOP_TOOLS)}

    assert {name: tool.input_schema for name, tool in tools.items()} == {
        "find_order": ORDER_INPUT_SCHEMA,
        "track_shipment": ORDER_INPUT_SCHEMA,
        "check_return": ORDER_INPUT_SCHEMA,
        "change_delivery_address": CHANGE_ADDRESS_INPUT_SCHEMA,
    }
    assert not ORDER_INPUT_SCHEMA["additionalProperties"]
    assert not CHANGE_ADDRESS_INPUT_SCHEMA["additionalProperties"]
    assert {name: tool.annotations.read_only_hint for name, tool in tools.items()} == {
        "find_order": True,
        "track_shipment": True,
        "check_return": True,
        "change_delivery_address": False,
    }
    assert tools["change_delivery_address"].annotations.destructive_hint
    assert ALLOWED_TOOLS == [
        "mcp__shop__find_order",
        "mcp__shop__track_shipment",
        "mcp__shop__check_return",
    ]


def test_find_order_describes_the_order_with_prices_in_euros():
    main(["seed"])

    with closing(storage.connect()) as conn:
        result = find_order(conn, 1042, "lucia.martin@example.com")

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

    with closing(storage.connect()) as conn:
        result = find_order(conn, 1042, "marco.rossi@example.com")

    assert json.loads(result) == {"found": False}


def test_track_shipment_describes_a_parcel_on_its_way():
    main(["seed"])

    with closing(storage.connect()) as conn:
        result = track_shipment(conn, 1042, "lucia.martin@example.com")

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

    with closing(storage.connect()) as conn:
        result = track_shipment(conn, 1044, "marco.rossi@example.com")

    assert json.loads(result) == {
        "found": True,
        "order_status": "processing",
        "shipment": None,
    }


def test_check_return_gives_the_status_and_the_last_day_to_return():
    main(["seed"])

    with closing(storage.connect()) as conn:
        result = check_return(
            conn, 1043, "lucia.martin@example.com", today=date(2026, 12, 13)
        )

    assert json.loads(result) == {
        "found": True,
        "return": {"status": "open", "return_by": "2026-12-24"},
    }


def test_change_delivery_address_sends_an_order_being_prepared_to_the_new_address():
    main(["seed"])

    with closing(storage.connect()) as conn:
        result = change_delivery_address(
            conn, 1044, "marco.rossi@example.com", NEW_ADDRESS
        )
        order = storage.get_order(conn, 1044)

    assert json.loads(result) == {
        "found": True,
        "changed": True,
        "delivery_address": NEW_ADDRESS,
    }
    assert order.delivery_address == NEW_ADDRESS


def test_change_delivery_address_leaves_an_order_that_has_left_the_shop():
    main(["seed"])

    with closing(storage.connect()) as conn:
        result = change_delivery_address(
            conn, 1042, "lucia.martin@example.com", NEW_ADDRESS
        )
        order = storage.get_order(conn, 1042)

    assert json.loads(result) == {
        "found": True,
        "changed": False,
        "order_status": "shipped",
    }
    assert order.delivery_address == LUCIA_ADDRESS


def test_change_delivery_address_says_when_no_order_matches():
    main(["seed"])

    with closing(storage.connect()) as conn:
        result = change_delivery_address(
            conn, 1044, "lucia.martin@example.com", NEW_ADDRESS
        )
        order = storage.get_order(conn, 1044)

    assert json.loads(result) == {"found": False}
    assert order.delivery_address == MARCO_ADDRESS


def test_only_a_change_the_order_can_make_is_shown_to_the_customer():
    main(["seed"])
    marco = {"order_number": 1044, "email": "marco.rossi@example.com"}

    with closing(storage.connect()) as conn:
        changes = [
            address_change(conn, {**tool_input, "address": NEW_ADDRESS})
            for tool_input in [
                marco,
                {**marco, "email": "lucia.martin@example.com"},
                {"order_number": 1042, "email": "lucia.martin@example.com"},
            ]
        ] + [address_change(conn, {**marco, "street": NEW_ADDRESS})]

    assert changes == [
        AddressChange(1044, MARCO_ADDRESS, NEW_ADDRESS),
        None,
        None,
        None,
    ]