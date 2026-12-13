import json
from contextlib import closing

from helpdeskly import main, storage
from helpdeskly.tools import run_tool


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