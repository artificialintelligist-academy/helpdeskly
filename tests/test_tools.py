import json
from contextlib import closing
from datetime import date

from helpdeskly import storage
from helpdeskly.cli import main
from helpdeskly.tools import (
    ALLOWED_TOOLS,
    ORDER_INPUT_SCHEMA,
    SHOP_TOOLS,
    check_return,
    find_order,
    sdk_tool,
    track_shipment,
)


def test_claude_gets_exactly_these_read_only_tools():
    main(["seed"])

    with closing(storage.connect()) as conn:
        tools = [sdk_tool(conn, shop_tool) for shop_tool in SHOP_TOOLS]

    assert [tool.name for tool in tools] == [
        "find_order",
        "track_shipment",
        "check_return",
    ]
    assert ALLOWED_TOOLS == [
        "mcp__shop__find_order",
        "mcp__shop__track_shipment",
        "mcp__shop__check_return",
    ]
    assert all(tool.input_schema == ORDER_INPUT_SCHEMA for tool in tools)
    assert not ORDER_INPUT_SCHEMA["additionalProperties"]
    assert all(tool.annotations.read_only_hint for tool in tools)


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