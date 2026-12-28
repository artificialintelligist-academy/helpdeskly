import asyncio
import json
import os
import sys
from contextlib import closing
from pathlib import Path

import pytest
from fakes import NEW_ADDRESS, order_1042
from mcp import Client, MCPError, StdioServerParameters

from helpdeskly import storage
from helpdeskly.cli import main
from helpdeskly.guards import MAX_FAILED_LOOKUPS
from helpdeskly.handoffs import hand_off
from helpdeskly.mcp_server import HANDOFFS_AT_ONCE, mcp_server
from helpdeskly.policy import returns_policy

LUCIA_1042 = {"order_number": 1042, "email": "lucia.martin@example.com"}


def call(name, arguments):
    """Call one tool the way another assistant does, and return its result."""

    async def connect_and_call():
        async with Client(mcp_server()) as client:
            return await client.call_tool(name, arguments)

    return asyncio.run(connect_and_call())


def test_other_assistants_get_exactly_these_tools_and_all_of_them_only_read():
    async def list_tools():
        async with Client(mcp_server()) as client:
            return (await client.list_tools()).tools

    tools = asyncio.run(list_tools())

    assert [(tool.name, tool.annotations.read_only_hint) for tool in tools] == [
        ("find_order", True),
        ("track_shipment", True),
        ("check_return", True),
        ("read_returns_policy", True),
        ("list_handoffs", True),
    ]


def test_another_assistant_gets_the_same_order_as_helpdeskly():
    main(["seed"])

    result = call("find_order", LUCIA_1042)

    assert not result.is_error
    assert json.loads(result.content[0].text) == json.loads(order_1042())


def test_another_assistant_can_read_the_returns_policy():
    main(["seed"])

    result = call("read_returns_policy", {})

    assert not result.is_error
    assert returns_policy() in result.content[0].text


def test_another_assistant_gets_the_oldest_handoffs_with_their_conversation():
    main(["seed"])
    marco = "marco.rossi@example.com"
    with closing(storage.connect()) as conn:
        with conn:
            conn.execute(
                "INSERT INTO web_messages (session_id, question, reply) "
                "VALUES ('conversation-0', 'Money back!', 'A person will reply.')"
            )
        for number in range(HANDOFFS_AT_ONCE + 1):
            # One address cannot have so many open.
            email = marco if number == 0 else f"customer-{number}@example.com"
            hand_off(conn, f"conversation-{number}", email, 1044, "Wants a refund.")

    result = json.loads(call("list_handoffs", {}).content[0].text)

    assert result["waiting"] == HANDOFFS_AT_ONCE + 1
    assert [handoff["id"] for handoff in result["handoffs"]] == [1, 2, 3, 4, 5]
    oldest = result["handoffs"][0]
    del oldest["created_at"]
    assert oldest == {
        "id": 1,
        "reply_to": marco,
        "order_number": 1044,
        "placed_with_reply_to": True,
        "summary": "Wants a refund.",
        "conversation": [{"question": "Money back!", "reply": "A person will reply."}],
    }


def test_an_input_that_breaks_the_schema_says_what_is_wrong():
    result = call("find_order", {"order_number": 1042})

    assert result.is_error
    assert result.content[0].text == (
        "Input validation error: 'email' is a required property"
    )


def test_a_tool_that_gives_money_back_is_unknown():
    async def ask_for_a_refund():
        async with Client(mcp_server()) as client:
            with pytest.raises(MCPError, match="Unknown tool: refund_order"):
                await client.call_tool("refund_order", LUCIA_1042)

    asyncio.run(ask_for_a_refund())


def test_an_open_server_does_not_stop_the_shop_from_changing_an_order():
    main(["seed"])
    marco_1044 = {"order_number": 1044, "email": "marco.rossi@example.com"}

    async def look_up_change_and_look_up_again():
        async with Client(mcp_server()) as client:
            await client.call_tool("find_order", marco_1044)
            with closing(storage.connect()) as conn:
                storage.change_delivery_address(conn, 1044, NEW_ADDRESS)
            return await client.call_tool("find_order", marco_1044)

    result = asyncio.run(look_up_change_and_look_up_again())

    order = json.loads(result.content[0].text)["order"]
    assert order["delivery_address"] == NEW_ADDRESS


def test_the_team_can_look_up_an_order_blocked_for_customers():
    main(["seed"])
    with closing(storage.connect()) as conn, conn:
        for number in range(MAX_FAILED_LOOKUPS):
            storage.add_failed_lookup(conn, 1042, f"guess{number}@example.com")

    result = call("find_order", LUCIA_1042)

    assert json.loads(result.content[0].text)["found"]


def test_the_mcp_command_creates_the_database_when_there_is_none(database):
    result = asyncio.run(call_command(database))

    assert json.loads(result.content[0].text) == {"found": False}


def test_the_mcp_command_serves_an_assistant_without_any_key(database):
    main(["seed"])

    result = asyncio.run(call_command(database))

    assert json.loads(result.content[0].text) == json.loads(order_1042())


async def call_command(database):
    """Look order 1042 up through helpdeskly mcp, with no key in its environment."""
    command = StdioServerParameters(
        command=str(Path(sys.executable).with_name("helpdeskly")),
        args=["mcp"],
        env={"HELPDESKLY_DB": str(database), "PATH": os.environ["PATH"]},
    )

    async with Client(command) as client:
        return await client.call_tool("find_order", LUCIA_1042)