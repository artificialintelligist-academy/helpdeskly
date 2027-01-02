import asyncio
import io
import logging
import tempfile
import warnings

import psycopg
from fake_api import FakeError
from fake_stripe import FakeStripe
from fakes import (
    ANSWER,
    FIRST_CONTENT,
    NEW_ADDRESS,
    ORDER_ANSWER,
    QUESTION,
    change_address_call,
    cited_reply,
    claude_response,
    fake_client,
    fake_shop,
    find_order_call,
    order_1042,
    payments,
    refund_order_call,
    shop_call,
    ticket_response,
    tool_result,
    track_shipment_call,
    without_cache_control,
)

from helpdeskly.agent.client import MODEL
from helpdeskly.agent.conversation import (
    REPLY_EFFORT,
    SYSTEM_PROMPT,
    Conversation,
    agent_options,
    never_confirm,
    not_confirmed_message,
)
from helpdeskly.agent.guards import (
    too_many_emails_message,
    too_many_failed_lookups_message,
)
from helpdeskly.agent.tools import SHOP_TOOLS, AddressChange, track_shipment
from helpdeskly.chat.conversations import ConversationStore
from helpdeskly.cli import main
from helpdeskly.db import storage
from helpdeskly.shop.orders import get_order
from helpdeskly.shop.seed import MARCO_ADDRESS
from helpdeskly.shop.tickets import Category, count_tickets

ADDRESS_ANSWER = "Done: order 1044 will go to Calle Mayor 5, 28013 Madrid."
REFUND_ANSWER = "Done: we have refunded the 9.50 EUR of order 1045 to your card."


def ask(question=QUESTION):
    """Run helpdeskly ask, filing the ticket with a fake client."""
    return main(["ask", question], client=fake_client([ticket_response()], []))


def no_tickets():
    with storage.open_database() as db:
        return count_tickets(db) == dict.fromkeys(Category, 0)


def test_ask_sends_the_question_with_the_shop_instructions(fake_api):
    fake_api.reply(claude_response([{"type": "text", "text": ANSWER}]))

    ask()

    [request] = fake_api.requests
    assert request["model"] == "claude-sonnet-5-5"
    assert request["output_config"] == {"effort": "medium"}
    assert request["system"][-1]["text"] == SYSTEM_PROMPT
    assert request["messages"][0]["role"] == "user"
    assert without_cache_control(request["messages"][0]["content"]) == FIRST_CONTENT


def test_ask_gives_claude_only_the_shop_tools(fake_api):
    fake_api.reply(claude_response([{"type": "text", "text": ANSWER}]))

    ask()

    [request] = fake_api.requests
    tools = [tool["name"] for tool in request["tools"] if not tool.get("defer_loading")]
    assert sorted(tools) == sorted(shop_tool.full_name for shop_tool in SHOP_TOOLS)


def test_ask_sends_the_message_to_no_request_but_the_reply(fake_api):
    fake_api.reply(*[claude_response([{"type": "text", "text": ANSWER}])] * 2)

    ask()

    assert [request["system"][-1]["text"] for request in fake_api.requests] == [
        SYSTEM_PROMPT
    ]


def test_ask_leaves_the_computers_own_claude_code_alone(fake_api, tmp_path):
    fake_api.reply(claude_response([{"type": "text", "text": ANSWER}]))

    ask()

    assert not (tmp_path / "claude").exists()


def test_claude_code_gets_no_stripe_key_and_no_database(tmp_path):
    with storage.open_database() as db:
        options = agent_options(
            db,
            payments(),
            tmp_path,
            MODEL,
            REPLY_EFFORT,
            never_confirm,
            "4b1e9a62-1c1f-4c8e-9d1a-6f0c2a7e5b30",
        )

    assert options.env["STRIPE_API_KEY"] == ""
    assert options.env["STRIPE_CHECKOUT_KEY"] == ""
    assert options.env["HELPDESKLY_DATABASE_URL"] == ""
    assert options.env["HELPDESKLY_READER_URL"] == ""
    assert options.env["PGPASSWORD"] == ""
    assert options.env["HELPDESKLY_READER_PASSWORD"] == ""


def hold_two_sittings(fake_api, store):
    """Answer QUESTION, close, and go on with the same conversation another day."""
    fake_api.reply(*[claude_response([{"type": "text", "text": ANSWER}])] * 2)

    async def two_sittings():
        with storage.open_database() as db:
            async with Conversation(db, payments(), store=store(db)) as conversation:
                await conversation.ask(QUESTION)
            async with Conversation(
                db, payments(), store=store(db), resume=conversation.id
            ) as conversation:
                await conversation.ask("Thanks!")

    asyncio.run(two_sittings())


def test_a_conversation_leaves_no_transcript_on_the_disk(
    fake_api, tmp_path, monkeypatch
):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    hold_two_sittings(fake_api, ConversationStore)

    assert list(tmp_path.rglob("*.jsonl")) == []


def environment(request):
    """The description of its environment that Claude Code adds to a request."""
    [message] = [m for m in request["messages"] if m["role"] == "system"]
    content = message["content"]
    if isinstance(content, str):
        return content
    return "".join(block["text"] for block in content)


def test_claude_always_works_in_the_same_empty_folder(fake_api, work_folder):
    hold_two_sittings(fake_api, ConversationStore)

    assert list(work_folder.iterdir()) == []
    for request in fake_api.requests:
        assert f"Primary working directory: {work_folder}\n" in environment(request)


def test_a_conversation_without_a_store_keeps_nothing_in_the_database(fake_api):
    fake_api.reply(claude_response([{"type": "text", "text": ANSWER}]))

    ask()

    with storage.open_database() as db, db.connection() as conn:
        entries = conn.execute(
            "SELECT COUNT(*) AS entries FROM conversation_entries"
        ).fetchone()["entries"]
    assert entries == 0


def test_a_conversation_that_cannot_be_saved_says_so(fake_api, caplog):
    class BrokenStore(ConversationStore):
        async def append(self, key, entries):
            raise psycopg.OperationalError("the database is down")

    fake_api.reply(claude_response([{"type": "text", "text": ANSWER}]))

    async def one_sitting():
        with storage.open_database() as db:
            async with Conversation(
                db, payments(), store=BrokenStore(db)
            ) as conversation:
                await conversation.ask(QUESTION)

    asyncio.run(one_sitting())

    assert caplog.messages[-1] == (
        "Part of the conversation was not saved, so it cannot go on another "
        "day. the database is down"
    )


def test_ask_prints_only_the_text_of_the_reply(fake_api, capsys):
    content = [
        {"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJl"},
        {"type": "text", "text": ANSWER},
    ]
    fake_api.reply(claude_response(content))

    exit_code = ask()

    output = capsys.readouterr()
    assert exit_code == 0
    assert output.out == ANSWER + "\n"
    assert output.err == ""


def test_ask_prints_the_passages_of_the_policy_the_reply_cites(fake_api, capsys):
    fake_api.reply(cited_reply())

    exit_code = ask()

    output = capsys.readouterr()
    assert exit_code == 0
    assert output.out == (
        "Sorry, opened coffee cannot be returned[1][2]. A sealed bag can go back[1].\n"
        "\n"
        "Sources:\n"
        '[1] Tostadero Norte returns policy: "Coffee can only be returned in its '
        'unopened bag, with the seal intact."\n'
        '[2] Tostadero Norte returns policy: "For reasons of hygiene, we cannot '
        'take back coffee once its bag has been opened."\n'
    )
    assert output.err == ""


def test_ask_runs_the_tool_and_sends_the_result_back(fake_api, capsys):
    main(["seed"])
    capsys.readouterr()
    tool_call = claude_response(
        [shop_call(find_order_call("toolu_01A", 1042))], stop_reason="tool_use"
    )
    fake_api.reply(tool_call, claude_response([{"type": "text", "text": ORDER_ANSWER}]))

    exit_code = ask()

    output = capsys.readouterr()
    assert exit_code == 0
    assert output.out == ORDER_ANSWER + "\n"
    assert output.err == ""
    assert len(fake_api.requests) == 2
    last_message = fake_api.requests[1]["messages"][-1]
    assert last_message["role"] == "user"
    assert without_cache_control(last_message["content"]) == [
        tool_result("toolu_01A", order_1042())
    ]


def ask_to_change_the_address(fake_api, monkeypatch, capsys, typed, call=None):
    """Run ask when Claude wants order 1044 to go to another address.

    typed is what the customer answers when asked to confirm. It returns the
    order's address after the answer.
    """
    main(["seed"])
    capsys.readouterr()
    monkeypatch.setattr("sys.stdin", io.StringIO(typed))
    fake_api.reply(
        claude_response(
            [shop_call(call or change_address_call("toolu_01A"))],
            stop_reason="tool_use",
        ),
        claude_response([{"type": "text", "text": ADDRESS_ANSWER}]),
    )
    ask()
    with storage.open_database() as db, db.connection() as conn:
        return get_order(conn, 1044).delivery_address


def sent_back(fake_api):
    """What Claude Code sent Claude after running its tool call."""
    last_message = fake_api.requests[1]["messages"][-1]
    return without_cache_control(last_message["content"])


def test_ask_changes_an_address_only_after_the_customer_confirms(
    fake_api, monkeypatch, capsys
):
    address = ask_to_change_the_address(fake_api, monkeypatch, capsys, "y\n")

    assert address == NEW_ADDRESS
    assert capsys.readouterr().out == (
        "Helpdeskly wants to send order 1044 to another address.\n"
        f"  From: {MARCO_ADDRESS}\n"
        f"  To:   {NEW_ADDRESS}\n"
        f"Confirm? [y/N] {ADDRESS_ANSWER}\n"
    )
    assert sent_back(fake_api) == [
        tool_result(
            "toolu_01A",
            f'{{"found": true, "changed": true, "delivery_address": "{NEW_ADDRESS}"}}',
        )
    ]


def test_ask_keeps_the_address_and_tells_claude_when_the_customer_does_not_confirm(
    fake_api, monkeypatch, capsys
):
    address = ask_to_change_the_address(fake_api, monkeypatch, capsys, "\n")

    assert address == MARCO_ADDRESS
    change = AddressChange(1044, MARCO_ADDRESS, NEW_ADDRESS)
    assert sent_back(fake_api) == [
        {
            "tool_use_id": "toolu_01A",
            "type": "tool_result",
            "content": not_confirmed_message(change),
            "is_error": True,
        }
    ]


def test_ask_refunds_a_cancelled_order_without_asking_anybody(fake_api, capsys):
    main(["seed"])
    stripe = FakeStripe()
    main(["pay-test-orders"], stripe_client=stripe.client())
    capsys.readouterr()
    fake_api.reply(
        claude_response(
            [shop_call(refund_order_call("toolu_01A", 1045))], stop_reason="tool_use"
        ),
        claude_response([{"type": "text", "text": REFUND_ANSWER}]),
    )

    main(
        ["ask", "I want my money back for order 1045."],
        client=fake_client([ticket_response()], []),
        stripe_client=stripe.client(),
    )

    assert capsys.readouterr().out == REFUND_ANSWER + "\n"
    assert sent_back(fake_api) == [
        tool_result(
            "toolu_01A",
            '{"found": true, "order_status": "cancelled", "refund": '
            '{"status": "refunded", "amount": "9.50 EUR"}}',
        )
    ]
    assert stripe.charges["ch_test_4"]["amount_refunded"] == 950


def test_ask_shows_nothing_about_an_order_placed_with_another_email(
    fake_api, monkeypatch, capsys
):
    call = change_address_call("toolu_01A", email="lucia.martin@example.com")

    address = ask_to_change_the_address(fake_api, monkeypatch, capsys, "y\n", call)

    assert address == MARCO_ADDRESS
    assert capsys.readouterr().out == ADDRESS_ANSWER + "\n"
    assert sent_back(fake_api) == [tool_result("toolu_01A", '{"found": false}')]


def test_ask_lets_the_sdk_answer_a_change_with_an_invalid_input(
    fake_api, monkeypatch, capsys
):
    call = change_address_call("toolu_01A")
    call["input"]["street"] = call["input"].pop("address")

    address = ask_to_change_the_address(fake_api, monkeypatch, capsys, "y\n", call)

    assert address == MARCO_ADDRESS
    assert capsys.readouterr().out == ADDRESS_ANSWER + "\n"
    assert sent_back(fake_api) == [
        {
            "tool_use_id": "toolu_01A",
            "type": "tool_result",
            "content": "Input validation error: 'address' is a required property",
            "is_error": True,
        }
    ]


def test_ask_does_not_warn_that_the_tools_that_read_run_without_asking(fake_api):
    fake_api.reply(claude_response([{"type": "text", "text": ANSWER}]))

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        ask()

    assert [str(warning.message) for warning in caught] == []


def test_ask_answers_every_tool_call_of_a_reply_in_one_message(fake_api):
    main(["seed"])
    two_calls = [
        shop_call(find_order_call("toolu_01A", 1042)),
        shop_call(find_order_call("toolu_01B", 9999)),
    ]
    fake_api.reply(
        claude_response(two_calls, stop_reason="tool_use"),
        claude_response([{"type": "text", "text": ORDER_ANSWER}]),
    )

    ask()

    last_message = fake_api.requests[1]["messages"][-1]
    assert without_cache_control(last_message["content"]) == [
        tool_result("toolu_01A", order_1042()),
        tool_result("toolu_01B", '{"found": false}'),
    ]


GUESSED_EMAILS = ["lucia@example.com", "lucia.m@example.com", "l.martin@example.com"]


def guessed_lookups():
    """Three calls to find_order for order 1042, each with a wrong email."""
    return [
        shop_call(find_order_call(f"toolu_0{number}", 1042, email))
        for number, email in enumerate(GUESSED_EMAILS, 1)
    ]


def test_ask_stops_a_fourth_email_even_when_claude_asks_for_all_at_once(fake_api):
    main(["seed"])
    calls = [*guessed_lookups(), shop_call(find_order_call("toolu_04", 1042))]
    fake_api.reply(
        claude_response(calls, stop_reason="tool_use"),
        claude_response([{"type": "text", "text": ANSWER}]),
    )

    ask()

    last_message = fake_api.requests[1]["messages"][-1]
    assert without_cache_control(last_message["content"]) == [
        {
            "type": "tool_result",
            "tool_use_id": "toolu_04",
            "content": (
                "PreToolUse:mcp__shop__find_order hook error: "
                f"{too_many_emails_message()}"
            ),
            "is_error": True,
        },
        *[tool_result(f"toolu_0{number}", '{"found": false}') for number in (1, 2, 3)],
    ]


def test_ask_does_not_ask_to_confirm_a_change_with_a_fourth_email(
    fake_api, monkeypatch, capsys
):
    main(["seed"])
    capsys.readouterr()
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    calls = [*guessed_lookups(), shop_call(change_address_call("toolu_04"))]
    fake_api.reply(
        claude_response(calls, stop_reason="tool_use"),
        claude_response([{"type": "text", "text": ANSWER}]),
    )

    ask()

    assert capsys.readouterr().out == ANSWER + "\n"
    with storage.open_database() as db, db.connection() as conn:
        assert get_order(conn, 1044).delivery_address == MARCO_ADDRESS


def test_ask_blocks_an_order_guessed_across_conversations(
    fake_api, monkeypatch, capsys
):
    main(["seed"])
    for email in [f"guess{number}@example.com" for number in range(5)]:
        call = shop_call(find_order_call("toolu_01", 1044, email))
        fake_api.reply(
            claude_response([call], stop_reason="tool_use"),
            claude_response([{"type": "text", "text": ANSWER}]),
        )
        ask()
    capsys.readouterr()
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    fake_api.reply(
        claude_response(
            [shop_call(change_address_call("toolu_02"))], stop_reason="tool_use"
        ),
        claude_response([{"type": "text", "text": ANSWER}]),
    )

    ask()

    last_message = fake_api.requests[-1]["messages"][-1]
    assert without_cache_control(last_message["content"]) == [
        {
            "type": "tool_result",
            "tool_use_id": "toolu_02",
            "content": too_many_failed_lookups_message(),
            "is_error": True,
        }
    ]
    assert capsys.readouterr().out == ANSWER + "\n"
    with storage.open_database() as db, db.connection() as conn:
        assert get_order(conn, 1044).delivery_address == MARCO_ADDRESS


def test_ask_stops_the_call_when_the_email_guard_fails(fake_api, monkeypatch):
    main(["seed"])

    def broken(email):
        raise RuntimeError("the guard broke")

    monkeypatch.setattr("helpdeskly.agent.guards.normalize_email", broken)
    fake_api.reply(
        claude_response(
            [shop_call(find_order_call("toolu_01A", 1042))], stop_reason="tool_use"
        ),
        claude_response([{"type": "text", "text": ANSWER}]),
    )

    ask()

    last_message = fake_api.requests[1]["messages"][-1]
    assert without_cache_control(last_message["content"]) == [
        {
            "type": "tool_result",
            "tool_use_id": "toolu_01A",
            "content": (
                "PreToolUse:mcp__shop__find_order hook error: [callback]: failed; "
                'blocking because onFailure is "block"\nHook callback hook_0 '
                "failed: the SDK host replied with an error or an invalid answer."
            ),
            "is_error": True,
        }
    ]


def test_ask_tells_claude_when_a_tool_fails_and_logs_why(fake_api, capsys, caplog):
    main(["seed"])
    capsys.readouterr()
    with storage.open_database() as db, db.connection() as conn:
        conn.execute(
            "UPDATE shipments SET shipped_on = 'infinity' WHERE order_number = 1042"
        )
    two_calls = [
        shop_call(track_shipment_call("toolu_01A", 1042)),
        shop_call(track_shipment_call("toolu_01B", 1043)),
    ]
    fake_api.reply(
        claude_response(two_calls, stop_reason="tool_use"),
        claude_response([{"type": "text", "text": ORDER_ANSWER}]),
    )

    exit_code = ask()

    assert exit_code == 0
    assert capsys.readouterr().out == ORDER_ANSWER + "\n"
    with storage.open_database() as db:
        order_1043 = track_shipment(fake_shop(db), 1043, "lucia.martin@example.com")
    last_message = fake_api.requests[1]["messages"][-1]
    assert without_cache_control(last_message["content"]) == [
        {
            "type": "tool_result",
            "tool_use_id": "toolu_01A",
            "content": (
                "track_shipment could not run because of a problem in the shop's "
                "systems. The problem is not the order number or the email, so do "
                "not ask the customer for them again, and do not call "
                "track_shipment again in this conversation."
            ),
            "is_error": True,
        },
        tool_result("toolu_01B", order_1043),
    ]
    [record] = caplog.records
    assert record.levelno == logging.ERROR
    assert record.getMessage() == "Tool track_shipment failed"
    assert isinstance(record.exc_info[1], psycopg.DataError)


def test_ask_stops_after_five_rounds_of_tools(fake_api, capsys):
    tool_call = claude_response(
        [shop_call(find_order_call("toolu_01A", 1042))], stop_reason="tool_use"
    )
    fake_api.reply(*[tool_call] * 7)

    exit_code = ask()

    output = capsys.readouterr()
    assert exit_code == 1
    assert len(fake_api.requests) == 6
    assert output.out == ""
    assert output.err == (
        "Claude still asked to run find_order after 5 rounds of tools, "
        "so Helpdeskly stopped.\n"
    )
    assert no_tickets()


def test_ask_warns_and_files_no_ticket_when_claude_declines(fake_api, capsys):
    refusal = claude_response(
        [],
        stop_reason="refusal",
        stop_details={"type": "refusal", "category": None, "explanation": None},
    )
    fake_api.reply(refusal, refusal)

    exit_code = ask()

    output = capsys.readouterr()
    assert exit_code == 1
    assert output.out == ""
    assert output.err == "Claude declined to answer this message.\n"
    assert no_tickets()


def test_ask_says_when_a_fallback_model_answered(fake_api, capsys):
    refusal = claude_response(
        [],
        stop_reason="refusal",
        stop_details={"type": "refusal", "category": "cyber", "explanation": None},
    )
    answer = claude_response(
        [{"type": "text", "text": ANSWER}], model="claude-sonnet-5"
    )
    fake_api.reply(refusal, refusal, answer)

    exit_code = ask()

    output = capsys.readouterr()
    assert exit_code == 0
    assert [request["model"] for request in fake_api.requests] == [
        "claude-sonnet-5-5",
        "claude-sonnet-5-5",
        "claude-sonnet-5",
    ]
    assert output.out == ANSWER + "\n"
    assert output.err == "Answered by the fallback model claude-sonnet-5.\n"


def test_ask_warns_and_files_no_ticket_when_the_reply_is_cut_off(fake_api, capsys):
    content = [{"type": "text", "text": "A person from the"}]
    fake_api.reply(*[claude_response(content, stop_reason="max_tokens")] * 4)

    exit_code = ask()

    output = capsys.readouterr()
    assert exit_code == 1
    assert output.out == ""
    assert output.err == "Reply cut off: it reached the most tokens a reply can have.\n"
    assert no_tickets()


def test_ask_explains_a_rejected_api_key(fake_api, capsys):
    rejected = FakeError(401, "authentication_error", "invalid x-api-key")
    fake_api.reply(*[rejected] * 3)

    exit_code = ask()

    output = capsys.readouterr()
    assert exit_code == 1
    assert output.out == ""
    assert output.err == "The API key was rejected. Check ANTHROPIC_API_KEY in .env.\n"
    assert no_tickets()


def test_ask_explains_a_rate_limit(fake_api, capsys):
    fake_api.reply(*[FakeError(429, "rate_limit_error", "Rate limited")] * 3)

    exit_code = ask()

    output = capsys.readouterr()
    assert exit_code == 1
    assert output.err == "Too many requests for this account. Try again in a minute.\n"


def test_ask_says_when_claude_is_not_available(fake_api, capsys):
    fake_api.reply(*[FakeError(529, "overloaded_error", "Overloaded")] * 3)

    exit_code = ask()

    output = capsys.readouterr()
    assert exit_code == 1
    assert output.err == "Claude is not available. Try again later.\n"


def test_ask_says_why_the_api_refused_the_request(fake_api, capsys):
    fake_api.reply(*[FakeError(400, "invalid_request_error", "Bad request")] * 4)

    exit_code = ask()

    output = capsys.readouterr()
    assert exit_code == 1
    assert output.err == "The API refused the request. API Error: 400 Bad request\n"