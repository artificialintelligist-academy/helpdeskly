import json
import logging
import re
from contextlib import closing

import anthropic
import httpx2
import pytest

from helpdeskly import main, storage
from helpdeskly.policy import RETURNS_POLICY_TITLE, returns_policy_document
from helpdeskly.support import (
    SYSTEM_PROMPT,
    TICKET_FORMAT,
    TICKET_SYSTEM_PROMPT,
    make_client,
)
from helpdeskly.tickets import Category
from helpdeskly.tools import TOOLS, find_order, track_shipment

TEST_KEY = "sk-ant-a••••••••••••••••••••••"
QUESTION = "Where is my order 1042?"
ANSWER = "A person from the team will check order 1042 and reply by email."
ORDER_ANSWER = "Your order 1042 was shipped. It has 2 bags of coffee and a grinder."
REQUEST_ID = "req_011HelpdesklyTest"
CACHE_CONTROL = {"type": "ephemeral"}
CACHED_POLICY = {**returns_policy_document(), "cache_control": CACHE_CONTROL}
FIRST_MESSAGE = {
    "role": "user",
    "content": [CACHED_POLICY, {"type": "text", "text": QUESTION}],
}
TICKET = {
    "category": "order",
    "order_numbers": [1042],
    "language": "en",
    "needs_person": True,
    "summary": "Asked where order 1042 is; told a person will reply by email.",
}


def claude_response(
    content, stop_reason="end_turn", stop_details=None, model="claude-opus-5-5"
):
    return {
        "id": "msg_01HelpdesklyTest",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "stop_details": stop_details,
        "usage": {"input_tokens": 120, "output_tokens": 40},
    }


def server_sent_events(events):
    """A streamed API response carrying these events."""
    body = "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    )
    return httpx2.Response(
        200,
        text=body,
        headers={"content-type": "text/event-stream", "request-id": REQUEST_ID},
    )


def message_start(message):
    start = {**message, "content": [], "stop_reason": None, "stop_details": None}
    return {"type": "message_start", "message": start}


def streamed(message):
    """The events the API streams to deliver this message."""
    events = [message_start(message), {"type": "ping"}]
    for index, block in enumerate(message["content"]):
        if block["type"] == "tool_use":
            start = {**block, "input": {}}
            delta = {
                "type": "input_json_delta",
                "partial_json": json.dumps(block["input"]),
            }
            events.append(
                {"type": "content_block_start", "index": index, "content_block": start}
            )
            events.append(
                {"type": "content_block_delta", "index": index, "delta": delta}
            )
        elif block["type"] == "text" and block.get("citations"):
            start = {"type": "text", "text": "", "citations": []}
            events.append(
                {"type": "content_block_start", "index": index, "content_block": start}
            )
            text_delta = {"type": "text_delta", "text": block["text"]}
            events.append(
                {"type": "content_block_delta", "index": index, "delta": text_delta}
            )
            for citation in block["citations"]:
                delta = {"type": "citations_delta", "citation": citation}
                events.append(
                    {"type": "content_block_delta", "index": index, "delta": delta}
                )
        else:
            events.append(
                {"type": "content_block_start", "index": index, "content_block": block}
            )
        events.append({"type": "content_block_stop", "index": index})
    events.append(
        {
            "type": "message_delta",
            "delta": {
                "stop_reason": message["stop_reason"],
                "stop_sequence": None,
                "stop_details": message["stop_details"],
            },
            "usage": message["usage"],
        }
    )
    events.append({"type": "message_stop"})
    return server_sent_events(events)


def ticket_response(ticket=TICKET, stop_reason="end_turn", content=None):
    """Claude's answer to the request that files the ticket, which is not streamed."""
    if content is None:
        content = [{"type": "text", "text": json.dumps(ticket)}]
    return httpx2.Response(
        200,
        json=claude_response(content, stop_reason=stop_reason),
        headers={"request-id": REQUEST_ID},
    )


def api_error(status, error_type, message):
    """An error response as the API sends it, asking to retry after 1 ms."""
    return httpx2.Response(
        status,
        json={
            "type": "error",
            "error": {"type": error_type, "message": message},
            "request_id": REQUEST_ID,
        },
        headers={"request-id": REQUEST_ID, "retry-after-ms": "1"},
    )


def fake_client(responses, requests):
    """Helpdeskly's real client whose HTTP calls are answered locally, in order."""
    pending = list(responses)

    def handler(request):
        requests.append(request)
        response = pending.pop(0)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, httpx2.Response):
            return response
        return streamed(response)

    return make_client(
        http_client=anthropic.DefaultHttpxClient(
            transport=httpx2.MockTransport(handler)
        )
    )


@pytest.fixture
def api_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", TEST_KEY)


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
        "model": "claude-opus-5-5",
        "max_tokens": 16000,
        "system": SYSTEM_PROMPT,
        "messages": [FIRST_MESSAGE],
        "tools": TOOLS,
        "cache_control": CACHE_CONTROL,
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


UNOPENED = "Coffee can only be returned in its unopened bag, with the seal intact. "
HYGIENE = (
    "For reasons of hygiene, we cannot take back coffee once its bag has been "
    "opened.\n\n"
)
CITED_ANSWER = "Sorry, opened coffee cannot be returned. A sealed bag can go back."


def policy_citation(cited_text):
    """A citation of a passage of the returns policy, as the API sends it."""
    start = returns_policy_document()["source"]["data"].index(cited_text)
    return {
        "type": "char_location",
        "cited_text": cited_text,
        "document_index": 0,
        "document_title": RETURNS_POLICY_TITLE,
        "start_char_index": start,
        "end_char_index": start + len(cited_text),
    }


def cited_reply():
    """A reply that cites two passages of the policy, one of them twice."""
    return claude_response(
        [
            {"type": "text", "text": "Sorry, "},
            {
                "type": "text",
                "text": "opened coffee cannot be returned",
                "citations": [policy_citation(UNOPENED), policy_citation(HYGIENE)],
            },
            {"type": "text", "text": ". "},
            {
                "type": "text",
                "text": "A sealed bag can go back",
                "citations": [policy_citation(UNOPENED)],
            },
            {"type": "text", "text": "."},
        ]
    )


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


def test_ask_files_the_ticket_with_the_reply_alone(api_key):
    requests = []
    client = fake_client([cited_reply(), ticket_response()], requests)

    main(["ask", QUESTION], client=client)

    ticket_request = json.loads(requests[1].content)
    assert ticket_request["messages"][0]["content"].endswith(
        f"<reply>\n{CITED_ANSWER}\n</reply>"
    )
    with closing(storage.connect()) as conn:
        (reply,) = conn.execute("SELECT reply FROM tickets").fetchone()
    assert reply == CITED_ANSWER


def test_ask_files_a_ticket_for_the_conversation(api_key):
    requests = []
    reply = claude_response([{"type": "text", "text": ANSWER}])
    client = fake_client([reply, ticket_response()], requests)

    exit_code = main(["ask", QUESTION], client=client)

    assert exit_code == 0
    assert json.loads(requests[1].content) == {
        "model": "claude-opus-5-5",
        "max_tokens": 16000,
        "system": TICKET_SYSTEM_PROMPT,
        "messages": [
            {
                "role": "user",
                "content": (
                    f"<customer_message>\n{QUESTION}\n</customer_message>\n\n"
                    f"<reply>\n{ANSWER}\n</reply>"
                ),
            }
        ],
        "output_config": {"effort": "low", "format": TICKET_FORMAT},
        "fallbacks": "default",
    }
    with closing(storage.connect()) as conn:
        row = conn.execute("SELECT * FROM tickets").fetchone()
        order_numbers = conn.execute("SELECT order_number FROM ticket_orders")
        assert [number for (number,) in order_numbers] == [1042]
    assert dict(row) | {"created_at": None} == {
        "id": 1,
        "created_at": None,
        "question": QUESTION,
        "reply": ANSWER,
        "category": "order",
        "language": "en",
        "needs_person": 1,
        "summary": TICKET["summary"],
    }


def assert_no_ticket_filed(capsys, exit_code, reason):
    output = capsys.readouterr()
    assert exit_code == 1
    assert output.out == ANSWER + "\n"
    assert output.err == f"No ticket filed. {reason}\n"
    with closing(storage.connect()) as conn:
        assert sum(storage.count_tickets(conn).values()) == 0


def test_ask_keeps_the_reply_when_the_ticket_cannot_be_filed(api_key, capsys):
    requests = []
    reply = claude_response([{"type": "text", "text": ANSWER}])
    rejected = api_error(401, "authentication_error", "invalid x-api-key")
    client = fake_client([reply, rejected], requests)

    exit_code = main(["ask", QUESTION], client=client)

    assert len(requests) == 2
    reason = (
        "The API key was rejected. Check ANTHROPIC_API_KEY in .env. "
        f"Request id: {REQUEST_ID}"
    )
    assert_no_ticket_filed(capsys, exit_code, reason)


def test_ask_keeps_the_reply_when_claude_declines_the_ticket(api_key, capsys):
    reply = claude_response([{"type": "text", "text": ANSWER}])
    declined = ticket_response(stop_reason="refusal", content=[])
    client = fake_client([reply, declined], [])

    exit_code = main(["ask", QUESTION], client=client)

    reason = "Claude did not finish the ticket (stop_reason: refusal)."
    assert_no_ticket_filed(capsys, exit_code, reason)


def test_ask_keeps_the_reply_when_the_ticket_is_cut_off(api_key, capsys):
    reply = claude_response([{"type": "text", "text": ANSWER}])
    content = [{"type": "text", "text": '{"category": "order", "order_nu'}]
    cut_off = ticket_response(stop_reason="max_tokens", content=content)
    client = fake_client([reply, cut_off], [])

    exit_code = main(["ask", QUESTION], client=client)

    reason = "The ticket was cut off: it reached the limit of 16000 tokens."
    assert_no_ticket_filed(capsys, exit_code, reason)


def test_ask_keeps_the_reply_when_the_ticket_is_not_valid(api_key, capsys):
    reply = claude_response([{"type": "text", "text": ANSWER}])
    invalid = ticket_response({**TICKET, "language": "English"})
    client = fake_client([reply, invalid], [])

    exit_code = main(["ask", QUESTION], client=client)

    reason = (
        "The ticket Claude wrote is not valid: language: String should match "
        "pattern '^[a-z]{2}$'."
    )
    assert_no_ticket_filed(capsys, exit_code, reason)


def test_ask_files_the_ticket_a_fallback_model_wrote(api_key):
    reply = claude_response([{"type": "text", "text": ANSWER}])
    fallback = {
        "type": "fallback",
        "from": {"model": "claude-opus-5-5"},
        "to": {"model": "claude-opus-4-8"},
        "trigger": {"type": "refusal", "category": "cyber"},
    }
    content = [fallback, {"type": "text", "text": json.dumps(TICKET)}]
    client = fake_client([reply, ticket_response(content=content)], [])

    exit_code = main(["ask", QUESTION], client=client)

    assert exit_code == 0
    with closing(storage.connect()) as conn:
        assert storage.count_tickets(conn)[Category.ORDER] == 1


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


def find_order_call(tool_use_id, order_number, email="lucia.martin@example.com"):
    return {
        "type": "tool_use",
        "id": tool_use_id,
        "name": "find_order",
        "input": {"order_number": order_number, "email": email},
    }


def track_shipment_call(tool_use_id, order_number):
    return {**find_order_call(tool_use_id, order_number), "name": "track_shipment"}


def order_1042_result(tool_use_id):
    with closing(storage.connect()) as conn:
        content = find_order(conn, 1042, "lucia.martin@example.com")
    return {"type": "tool_result", "tool_use_id": tool_use_id, "content": content}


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
        "model": "claude-opus-5-5",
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


def logged_requests(caplog):
    """The requests Helpdeskly logged, with their time replaced by 0.0 s."""
    return [re.sub(r"\d+\.\d s$", "0.0 s", message) for message in caplog.messages]


def test_verbose_logs_the_tokens_and_time_of_each_request(api_key, caplog):
    main(["seed"])
    tool_call = claude_response(
        [find_order_call("toolu_01A", 1042)], stop_reason="tool_use"
    )
    answer = claude_response([{"type": "text", "text": ORDER_ANSWER}])
    answer["usage"] = {
        "input_tokens": 85,
        "cache_read_input_tokens": 1290,
        "cache_creation_input_tokens": 230,
        "output_tokens": 60,
    }
    client = fake_client([tool_call, answer, ticket_response()], [])

    exit_code = main(["--verbose", "ask", QUESTION], client=client)

    assert exit_code == 0
    assert logged_requests(caplog) == [
        (
            "Reply request: 120 input tokens, 0 read from the cache, 0 written to "
            "the cache, 40 output tokens, 0.0 s"
        ),
        (
            "Reply request: 85 input tokens, 1290 read from the cache, 230 written "
            "to the cache, 60 output tokens, 0.0 s"
        ),
        (
            "Ticket request: 120 input tokens, 0 read from the cache, 0 written to "
            "the cache, 40 output tokens, 0.0 s"
        ),
    ]


def test_without_verbose_no_request_is_logged(api_key, caplog):
    reply = claude_response([{"type": "text", "text": ANSWER}])
    client = fake_client([reply, ticket_response()], [])

    exit_code = main(["ask", QUESTION], client=client)

    assert exit_code == 0
    assert caplog.messages == []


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
        "from": {"model": "claude-opus-5-5"},
        "to": {"model": "claude-opus-4-8"},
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
        content, stop_reason="tool_use", model="claude-opus-4-8"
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
                "from": {"model": "claude-opus-5-5"},
                "to": {"model": "claude-opus-4-8"},
                "trigger": {"type": "refusal", "category": "cyber"},
            },
            {"type": "text", "text": ANSWER},
        ],
        model="claude-opus-4-8",
    )
    response["usage"]["iterations"] = [
        {
            "type": "message",
            "model": "claude-opus-5-5",
            "input_tokens": 120,
            "output_tokens": 0,
        },
        {
            "type": "fallback_message",
            "model": "claude-opus-4-8",
            "input_tokens": 120,
            "output_tokens": 40,
        },
    ]
    client = fake_client([response, ticket_response()], [])

    exit_code = main(["ask", QUESTION], client=client)

    output = capsys.readouterr()
    assert exit_code == 0
    assert output.out == ANSWER + "\n"
    assert output.err == "Answered by the fallback model claude-opus-4-8.\n"


def test_ask_retries_when_claude_is_overloaded(api_key, capsys):
    requests = []
    overloaded = api_error(529, "overloaded_error", "Overloaded")
    reply = claude_response([{"type": "text", "text": ANSWER}])
    client = fake_client([overloaded, reply, ticket_response()], requests)

    exit_code = main(["ask", QUESTION], client=client)

    assert exit_code == 0
    assert len(requests) == 3
    assert capsys.readouterr().out == ANSWER + "\n"


def test_ask_gives_up_after_three_attempts(api_key, capsys):
    requests = []
    overloaded = api_error(529, "overloaded_error", "Overloaded")
    client = fake_client([overloaded] * 3, requests)

    exit_code = main(["ask", QUESTION], client=client)

    output = capsys.readouterr()
    assert exit_code == 1
    assert len(requests) == 3
    assert output.out == ""
    assert output.err == (
        "Claude is not available (overloaded_error). Try again later. "
        f"Request id: {REQUEST_ID}\n"
    )


def test_ask_does_not_retry_an_error_in_the_middle_of_the_reply(api_key, capsys):
    requests = []
    broken_stream = server_sent_events(
        [
            message_start(claude_response([])),
            {
                "type": "error",
                "error": {"type": "overloaded_error", "message": "Overloaded"},
                "request_id": REQUEST_ID,
            },
        ]
    )
    client = fake_client([broken_stream], requests)

    exit_code = main(["ask", QUESTION], client=client)

    assert exit_code == 1
    assert len(requests) == 1
    assert capsys.readouterr().err == (
        "Claude is not available (overloaded_error). Try again later. "
        f"Request id: {REQUEST_ID}\n"
    )


def test_ask_explains_a_rate_limit(api_key, capsys):
    rate_limited = api_error(429, "rate_limit_error", "Rate limited")
    client = fake_client([rate_limited] * 3, [])

    exit_code = main(["ask", QUESTION], client=client)

    assert exit_code == 1
    assert capsys.readouterr().err == (
        "Too many requests for this account. Try again in a minute. "
        f"Request id: {REQUEST_ID}\n"
    )


def test_ask_does_not_retry_a_rejected_key(api_key, capsys):
    requests = []
    rejected = api_error(401, "authentication_error", "invalid x-api-key")
    client = fake_client([rejected], requests)

    exit_code = main(["ask", QUESTION], client=client)

    assert exit_code == 1
    assert len(requests) == 1
    assert capsys.readouterr().err == (
        "The API key was rejected. Check ANTHROPIC_API_KEY in .env. "
        f"Request id: {REQUEST_ID}\n"
    )


def test_ask_explains_a_refused_request(api_key, capsys):
    requests = []
    refused = api_error(400, "invalid_request_error", "max_tokens: too large")
    client = fake_client([refused], requests)

    exit_code = main(["ask", QUESTION], client=client)

    assert exit_code == 1
    assert len(requests) == 1
    assert capsys.readouterr().err == (
        "The API refused the request (invalid_request_error): max_tokens: too large "
        f"Request id: {REQUEST_ID}\n"
    )


def test_ask_gives_up_when_claude_does_not_reply_in_time(api_key, capsys):
    requests = []
    client = fake_client([httpx2.ReadTimeout("timed out")] * 3, requests)

    exit_code = main(["ask", QUESTION], client=client)

    assert exit_code == 1
    assert len(requests) == 3
    expected = "Claude sent nothing for 60 s. Try again later.\n"
    assert capsys.readouterr().err == expected


def test_ask_explains_when_the_api_cannot_be_reached(api_key, capsys):
    client = fake_client([httpx2.ConnectError("connection refused")] * 3, [])

    exit_code = main(["ask", QUESTION], client=client)

    assert exit_code == 1
    assert capsys.readouterr().err == (
        "Could not reach the Anthropic API. Check your internet connection.\n"
    )


def test_ask_does_not_call_claude_without_a_key(monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    requests = []
    reply = claude_response([{"type": "text", "text": ANSWER}])
    client = fake_client([reply], requests)

    exit_code = main(["ask", QUESTION], client=client)

    assert exit_code == 1
    assert requests == []
    assert capsys.readouterr().err.startswith("ANTHROPIC_API_KEY: missing\n")


def test_the_commands_are_doctor_ask_chat_seed_and_tickets(capsys):
    with pytest.raises(SystemExit):
        main(["--help"])

    assert "{doctor,ask,chat,seed,tickets}" in capsys.readouterr().out


FILE_ID = "file_011HelpdesklyInvoice"
INVOICE_QUESTION = "Where is my order? My invoice is attached."


def file_uploaded():
    """The API's answer to the upload of the customer's invoice."""
    return httpx2.Response(
        200,
        json={
            "id": FILE_ID,
            "type": "file",
            "filename": "invoice-1042.pdf",
            "mime_type": "application/pdf",
            "size_bytes": 8,
            "created_at": "2026-12-13T10:00:00Z",
            "downloadable": False,
            "expires_at": "2026-12-13T11:00:00Z",
        },
        headers={"request-id": REQUEST_ID},
    )


def file_deleted():
    return httpx2.Response(
        200,
        json={"id": FILE_ID, "type": "file_deleted"},
        headers={"request-id": REQUEST_ID},
    )


@pytest.fixture
def invoice(tmp_path):
    path = tmp_path / "invoice-1042.pdf"
    path.write_bytes(b"%PDF-1.7")
    return path


def test_ask_uploads_the_attachment_and_sends_it_before_the_question(
    api_key, invoice
):
    requests = []
    reply = claude_response([{"type": "text", "text": ANSWER}])
    responses = [file_uploaded(), reply, file_deleted(), ticket_response()]
    client = fake_client(responses, requests)

    main(["ask", INVOICE_QUESTION, "--attach", str(invoice)], client=client)

    upload = requests[0]
    assert (upload.method, str(upload.url)) == (
        "POST",
        "https://api.anthropic.com/v1/files",
    )
    assert "anthropic-beta" not in upload.headers
    assert b'name="expires_in_seconds"\r\n\r\n3600\r\n' in upload.content
    assert (
        b'filename="invoice-1042.pdf"\r\nContent-Type: application/pdf\r\n\r\n%PDF-1.7'
        in upload.content
    )
    assert json.loads(requests[1].content)["messages"] == [
        {
            "role": "user",
            "content": [
                CACHED_POLICY,
                {
                    "type": "document",
                    "source": {"type": "file", "file_id": FILE_ID},
                    "title": "invoice-1042.pdf",
                    "citations": {"enabled": True},
                },
                {"type": "text", "text": INVOICE_QUESTION},
            ],
        }
    ]


def test_ask_deletes_the_attachment_once_claude_has_answered(api_key, invoice):
    requests = []
    reply = claude_response([{"type": "text", "text": ANSWER}])
    responses = [file_uploaded(), reply, file_deleted(), ticket_response()]
    client = fake_client(responses, requests)

    exit_code = main(
        ["ask", INVOICE_QUESTION, "--attach", str(invoice)], client=client
    )

    assert exit_code == 0
    delete = requests[2]
    assert (delete.method, str(delete.url)) == (
        "DELETE",
        f"https://api.anthropic.com/v1/files/{FILE_ID}",
    )
    assert len(requests) == 4


def test_ask_deletes_the_attachment_even_when_claude_fails(api_key, invoice):
    requests = []
    refused = api_error(400, "invalid_request_error", "Bad request.")
    client = fake_client([file_uploaded(), refused, file_deleted()], requests)

    exit_code = main(
        ["ask", INVOICE_QUESTION, "--attach", str(invoice)], client=client
    )

    assert exit_code == 1
    assert [request.method for request in requests] == ["POST", "POST", "DELETE"]


def test_ask_refuses_an_attachment_claude_cannot_read(api_key, tmp_path, capsys):
    photo = tmp_path / "grinder-1042.heic"
    photo.write_bytes(b"heic")
    requests = []
    client = fake_client([], requests)

    exit_code = main(
        ["ask", INVOICE_QUESTION, "--attach", str(photo)], client=client
    )

    assert exit_code == 1
    assert requests == []
    assert capsys.readouterr().err == (
        "grinder-1042.heic cannot be read: Helpdeskly reads PDF files and JPEG, "
        "PNG, GIF and WebP images.\n"
    )


def test_a_file_that_cannot_be_deleted_does_not_hide_the_reply(
    api_key, invoice, capsys, caplog
):
    reply = claude_response([{"type": "text", "text": ANSWER}])
    unavailable = api_error(503, "api_error", "Internal server error.")
    responses = [file_uploaded(), reply, *[unavailable] * 3, ticket_response()]
    client = fake_client(responses, [])

    exit_code = main(
        ["ask", INVOICE_QUESTION, "--attach", str(invoice)], client=client
    )

    assert exit_code == 0
    assert capsys.readouterr().out == ANSWER + "\n"
    [record] = caplog.records
    assert record.levelname == "WARNING"
    assert record.getMessage() == (
        f"Could not delete invoice-1042.pdf ({FILE_ID}). "
        "It expires at 2026-12-13 11:00:00+00:00."
    )