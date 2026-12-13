import json
from contextlib import closing
from datetime import date

from helpdeskly import storage
from helpdeskly.cli import main
from helpdeskly.tools import TOOL_FUNCTIONS, TOOLS, check_return, run_tool


def test_claude_gets_exactly_these_strict_tools_and_each_one_runs():
    names = ["find_order", "track_shipment", "check_return"]
    assert [tool["name"] for tool in TOOLS] == names
    assert list(TOOL_FUNCTIONS) == names
    assert all(tool["strict"] for tool in TOOLS)
    assert all(not tool["input_schema"]["additionalProperties"] for tool in TOOLS)


def test_find_order_describes_the_order_with_prices_in_euros():
    main(["seed"])

    with closing(storage.connect()) as conn:
        result = run_tool(
            conn,
            "find_order",
            {"order_number": 1042, "email": "lucia.martin@example.com"},
        )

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
        result = run_tool(
            conn,
            "find_order",
            {"order_number": 1042, "email": "marco.rossi@example.com"},
        )

    assert json.loads(result) == {"found": False}


def test_track_shipment_describes_a_parcel_on_its_way():
    main(["seed"])

    with closing(storage.connect()) as conn:
        result = run_tool(
            conn,
            "track_shipment",
            {"order_number": 1042, "email": "lucia.martin@example.com"},
        )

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
        result = run_tool(
            conn,
            "track_shipment",
            {"order_number": 1044, "email": "marco.rossi@example.com"},
        )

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