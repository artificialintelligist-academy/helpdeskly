import json
import logging
from contextlib import closing

from fakes import (
    ANSWER,
    CACHE_CONTROL,
    FIRST_MESSAGE,
    ORDER_ANSWER,
    QUESTION,
    cited_reply,
    claude_response,
    fake_client,
    find_order_call,
    order_1042_result,
    ticket_response,
    track_shipment_call,
)

from helpdeskly import storage
from helpdeskly.agent import SYSTEM_PROMPT
from helpdeskly.cli import main
from helpdeskly.tickets import Category
from helpdeskly.tools import TOOLS, track_shipment


def test_ask_sends_the_question_with_the_shop_instructions(api_key):
    requests = []
    reply = claude_response([{"type": "text", "text": ANSWER}])
    client = fake_client([reply, ticket_response()], requests)

    main(["ask", QUESTION], client=client)

    assert len(requests) == 2
    assert requests[0].url == "https://api.anthropic.com/v1/messages"
    assert requests[0].headers["anthropic-beta"] == (
        "server-side-fallback-2026-07-01,compact-2026-09-04"
    )
    assert requests[0].extensions["timeout"] == {
        "connect": 5,
        "read": 60,
        "write": 60,
        "pool": 60,
    }
    assert json.loads(requests[0].content) == {
        "model": "claude-sonnet-5-5",
        "max_tokens": 16000,
        "system": SYSTEM_PROMPT,
        "messages": [FIRST_MESSAGE],
        "tools": TOOLS,
        "cache_control": CACHE_CONTROL,
        "output_config": {"effort": "medium"},
        "fallbacks": "default",
        "stream": True,
    }


def test_ask_prints_only_the_text_of_the_reply(api_key, capsys):
    content = [
        {"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJl"},
        {"type": "text", "text": ANSWER},
    ]
    client = fake_client([claude_response(content), ticket_response()], [])

    exit_code = main(["ask", QUESTION], client=client)

    output = capsys.readouterr()
    assert exit_code == 0
    assert output.out == ANSWER + "\n"
    assert output.err == ""


def test_ask_prints_the_passages_of_the_policy_the_reply_cites(api_key, capsys):
    client = fake_client([cited_reply(), ticket_response()], [])

    exit_code = main(["ask", QUESTION], client=client)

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


def test_ask_warns_and_files_no_ticket_when_the_reply_is_cut_off(api_key, capsys):
    requests = []
    content = [{"type": "text", "text": "A person from the"}]
    cut_off = claude_response(content, stop_reason="max_tokens")
    client = fake_client([cut_off], requests)

    exit_code = main(["ask", QUESTION], client=client)

    output = capsys.readouterr()
    assert exit_code == 1
    assert len(requests) == 1
    assert output.out == "A person from the\n"
    assert output.err == "Reply cut off: it reached the limit of 16000 tokens.\n"
    with closing(storage.connect()) as conn:
        assert storage.count_tickets(conn) == dict.fromkeys(Category, 0)


def test_ask_runs_the_tool_and_sends_the_result_back(api_key, capsys):
    main(["seed"])
    capsys.readouterr()
    requests = []
    thinking = {"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJl"}
    tool_call = claude_response(
        [thinking, find_order_call("toolu_01A", 1042)], stop_reason="tool_use"
    )
    answer = claude_response([{"type": "text", "text": ORDER_ANSWER}])
    client = fake_client([tool_call, answer, ticket_response()], requests)

    exit_code = main(["ask", QUESTION], client=client)

    output = capsys.readouterr()
    assert exit_code == 0
    assert output.out == ORDER_ANSWER + "\n"
    assert output.err == ""
    assert len(requests) == 3
    assert json.loads(requests[1].content) == {
        "model": "claude-sonnet-5-5",
        "max_tokens": 16000,
        "system": SYSTEM_PROMPT,
        "messages": [
            FIRST_MESSAGE,
            {
                "role": "assistant",
                "content": [thinking, find_order_call("toolu_01A", 1042)],
            },
            {"role": "user", "content": [order_1042_result("toolu_01A")]},
        ],
        "tools": TOOLS,
        "cache_control": CACHE_CONTROL,
        "output_config": {"effort": "medium"},
        "fallbacks": "default",
        "stream": True,
    }


def test_ask_answers_every_tool_call_of_a_reply_in_one_message(api_key):
    main(["seed"])
    requests = []
    two_calls = [find_order_call("toolu_01A", 1042), find_order_call("toolu_01B", 9999)]
    tool_calls = claude_response(two_calls, stop_reason="tool_use")
    answer = claude_response([{"type": "text", "text": ORDER_ANSWER}])
    client = fake_client([tool_calls, answer, ticket_response()], requests)

    main(["ask", QUESTION], client=client)

    assert json.loads(requests[1].content)["messages"][2] == {
        "role": "user",
        "content": [
            order_1042_result("toolu_01A"),
            {
                "type": "tool_result",
                "tool_use_id": "toolu_01B",
                "content": '{"found": false}',
            },
        ],
    }


def test_ask_tells_claude_when_a_tool_fails_and_logs_why(api_key, capsys, caplog):
    main(["seed"])
    capsys.readouterr()
    with closing(storage.connect()) as conn, conn:
        conn.execute(
            "UPDATE shipments SET shipped_on = '09/12/2026' WHERE order_number = 1042"
        )
    requests = []
    two_calls = [
        track_shipment_call("toolu_01A", 1042),
        track_shipment_call("toolu_01B", 1043),
    ]
    tool_calls = claude_response(two_calls, stop_reason="tool_use")
    answer = claude_response([{"type": "text", "text": ORDER_ANSWER}])
    client = fake_client([tool_calls, answer, ticket_response()], requests)

    exit_code = main(["ask", QUESTION], client=client)

    assert exit_code == 0
    assert capsys.readouterr().out == ORDER_ANSWER + "\n"
    with closing(storage.connect()) as conn:
        order_1043 = track_shipment(conn, 1043, "lucia.martin@example.com")
    assert json.loads(requests[1].content)["messages"][2] == {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": "toolu_01A",
                "content": (
                    "track_shipment could not run because of a problem in the "
                    "shop's systems. The problem is not the order number or the "
                    "email, so do not ask the customer for them again, and do not "
                    "call track_shipment again in this conversation."
                ),
                "is_error": True,
            },
            {"type": "tool_result", "tool_use_id": "toolu_01B", "content": order_1043},
        ],
    }
    [record] = caplog.records
    assert record.levelno == logging.ERROR
    assert record.getMessage() == "Tool track_shipment failed"
    assert str(record.exc_info[1]) == "Invalid isoformat string: '09/12/2026'"


def test_ask_drops_what_the_declining_model_left_before_a_fallback(api_key):
    main(["seed"])
    requests = []
    fallback = {
        "type": "fallback",
        "from": {"model": "claude-sonnet-5-5"},
        "to": {"model": "claude-sonnet-5"},
        "trigger": {"type": "refusal", "category": "cyber"},
    }
    text = {"type": "text", "text": "Let me look up your order."}
    content = [
        {"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJl"},
        text,
        find_order_call("toolu_01A", 1042),
        fallback,
        find_order_call("toolu_01B", 1042),
    ]
    tool_calls = claude_response(
        content, stop_reason="tool_use", model="claude-sonnet-5"
    )
    answer = claude_response([{"type": "text", "text": ORDER_ANSWER}])
    client = fake_client([tool_calls, answer, ticket_response()], requests)

    main(["ask", QUESTION], client=client)

    assert json.loads(requests[1].content)["messages"][1:] == [
        {
            "role": "assistant",
            "content": [text, fallback, find_order_call("toolu_01B", 1042)],
        },
        {"role": "user", "content": [order_1042_result("toolu_01B")]},
    ]


def test_ask_stops_after_five_rounds_of_tools(api_key, capsys):
    requests = []
    tool_call = claude_response(
        [find_order_call("toolu_01A", 1042)], stop_reason="tool_use"
    )
    client = fake_client([tool_call] * 6, requests)

    exit_code = main(["ask", QUESTION], client=client)

    output = capsys.readouterr()
    assert exit_code == 1
    assert len(requests) == 6
    assert output.out == ""
    assert output.err == (
        "Claude still asked to run find_order after 5 rounds of tools, "
        "so Helpdeskly stopped.\n"
    )


def test_ask_warns_when_claude_stops_for_another_reason(api_key, capsys):
    response = claude_response(
        [],
        stop_reason="refusal",
        stop_details={"type": "refusal", "category": None, "explanation": None},
    )
    client = fake_client([response], [])

    exit_code = main(["ask", QUESTION], client=client)

    output = capsys.readouterr()
    assert exit_code == 1
    assert output.out == ""
    assert output.err == "Claude stopped without finishing (stop_reason: refusal).\n"


def test_ask_says_when_a_fallback_model_answered(api_key, capsys):
    response = claude_response(
        [
            {
                "type": "fallback",
                "from": {"model": "claude-sonnet-5-5"},
                "to": {"model": "claude-sonnet-5"},
                "trigger": {"type": "refusal", "category": "cyber"},
            },
            {"type": "text", "text": ANSWER},
        ],
        model="claude-sonnet-5",
    )
    response["usage"]["iterations"] = [
        {
            "type": "message",
            "model": "claude-sonnet-5-5",
            "input_tokens": 120,
            "output_tokens": 0,
        },
        {
            "type": "fallback_message",
            "model": "claude-sonnet-5",
            "input_tokens": 120,
            "output_tokens": 40,
        },
    ]
    client = fake_client([response, ticket_response()], [])

    exit_code = main(["ask", QUESTION], client=client)

    output = capsys.readouterr()
    assert exit_code == 0
    assert output.out == ANSWER + "\n"
    assert output.err == "Answered by the fallback model claude-sonnet-5.\n"