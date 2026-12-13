import io
import json
from contextlib import closing

import pytest
from test_ask import (
    ANSWER,
    CACHE_CONTROL,
    CACHED_POLICY,
    ORDER_ANSWER,
    QUESTION,
    TICKET,
    api_error,
    claude_response,
    fake_client,
    logged_requests,
    ticket_response,
)

from helpdeskly import main, storage
from helpdeskly.support import COMPACTION_INSTRUCTIONS, SYSTEM_PROMPT, TOOLS

TEST_KEY = "sk-ant-a••••••••••••••••••••••"
FOLLOW_UP = "And when will it arrive? My email is lucia.martin@example.com"
SUMMARY = (
    "Lucia (lucia.martin@example.com, writes in English) asked where order "
    "1042 is. It shipped on 9 December 2026 with Northline Express, tracking "
    "NLX0428193. Nothing is open."
)
COMPACTION_BLOCK = {"type": "compaction", "content": SUMMARY, "signature": "c2lnbg=="}
LONG_CONVERSATION = {
    "input_tokens": 100000,
    "cache_read_input_tokens": 40000,
    "output_tokens": 10001,
}


@pytest.fixture
def api_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", TEST_KEY)


@pytest.fixture
def customer(monkeypatch):
    """Type these lines into the chat, as the customer would."""

    def types(*lines):
        typed = "".join(f"{line}\n" for line in lines)
        monkeypatch.setattr("sys.stdin", io.StringIO(typed))

    return types


def reply(text, usage=None):
    message = claude_response([{"type": "text", "text": text}])
    if usage:
        message["usage"] = usage
    return message


def summary(stop_reason="compaction"):
    """Claude's answer to the request that summarizes the conversation."""
    content = []
    if stop_reason == "compaction":
        content = [COMPACTION_BLOCK]
    message = claude_response(content, stop_reason=stop_reason)
    message["usage"] = {
        "input_tokens": 0,
        "output_tokens": 0,
        "iterations": [
            {
                "type": "compaction",
                "input_tokens": 4,
                "cache_read_input_tokens": 2983,
                "cache_creation_input_tokens": 0,
                "output_tokens": 310,
            }
        ],
    }
    return message


def sent_messages(request):
    return json.loads(request.content)["messages"]


def test_chat_sends_the_whole_conversation_with_each_message(api_key, customer):
    customer(QUESTION, "", FOLLOW_UP)
    requests = []
    responses = [reply(ANSWER), reply(ORDER_ANSWER), ticket_response()]
    client = fake_client(responses, requests)

    exit_code = main(["chat"], client=client)

    assert exit_code == 0
    assert sent_messages(requests[1]) == [
        {
            "role": "user",
            "content": [CACHED_POLICY, {"type": "text", "text": QUESTION}],
        },
        {"role": "assistant", "content": [{"type": "text", "text": ANSWER}]},
        {"role": "user", "content": [{"type": "text", "text": FOLLOW_UP}]},
    ]


def test_chat_prints_each_reply_after_the_prompt(api_key, customer, capsys):
    customer(QUESTION, FOLLOW_UP)
    responses = [reply(ANSWER), reply(ORDER_ANSWER), ticket_response()]

    main(["chat"], client=fake_client(responses, []))

    output = capsys.readouterr()
    assert output.out == f"> {ANSWER}\n> {ORDER_ANSWER}\n> \n"
    assert output.err == "Write exit or press Ctrl+D to end the chat.\n"


def test_chat_ends_when_the_customer_writes_exit(api_key, customer):
    customer(QUESTION, "Exit", FOLLOW_UP)
    requests = []
    client = fake_client([reply(ANSWER), ticket_response()], requests)

    exit_code = main(["chat"], client=client)

    assert exit_code == 0
    assert len(requests) == 2


def test_chat_files_one_ticket_for_the_whole_conversation(api_key, customer):
    customer(QUESTION, FOLLOW_UP)
    requests = []
    responses = [reply(ANSWER), reply(ORDER_ANSWER), ticket_response()]
    client = fake_client(responses, requests)

    main(["chat"], client=client)

    assert sent_messages(requests[2]) == [
        {
            "role": "user",
            "content": (
                f"<customer_message>\n{QUESTION}\n</customer_message>\n\n"
                f"<reply>\n{ANSWER}\n</reply>\n\n"
                f"<customer_message>\n{FOLLOW_UP}\n</customer_message>\n\n"
                f"<reply>\n{ORDER_ANSWER}\n</reply>"
            ),
        }
    ]
    with closing(storage.connect()) as conn:
        rows = conn.execute("SELECT question, reply, summary FROM tickets").fetchall()
    assert [tuple(row) for row in rows] == [
        (
            f"{QUESTION}\n\n{FOLLOW_UP}",
            f"{ANSWER}\n\n{ORDER_ANSWER}",
            TICKET["summary"],
        )
    ]


def test_chat_without_messages_calls_nobody(api_key, customer):
    customer()
    requests = []

    exit_code = main(["chat"], client=fake_client([], requests))

    assert exit_code == 0
    assert requests == []


def test_chat_summarizes_a_long_conversation_before_the_next_reply(
    api_key, customer, capsys
):
    customer(QUESTION, FOLLOW_UP)
    requests = []
    responses = [
        reply(ANSWER, LONG_CONVERSATION),
        summary(),
        reply(ORDER_ANSWER),
        ticket_response(),
    ]
    client = fake_client(responses, requests)

    exit_code = main(["chat"], client=client)

    assert exit_code == 0
    assert requests[1].headers["anthropic-beta"] == "compact-2026-09-04"
    assert json.loads(requests[1].content) == {
        "model": "claude-opus-5-5",
        "max_tokens": 16000,
        "system": SYSTEM_PROMPT,
        "messages": sent_messages(requests[0])
        + [{"role": "assistant", "content": [{"type": "text", "text": ANSWER}]}],
        "tools": TOOLS,
        "cache_control": CACHE_CONTROL,
        "compaction": {"type": "summarize", "instructions": COMPACTION_INSTRUCTIONS},
        "stream": True,
    }
    assert capsys.readouterr().err.endswith(
        "Summarized the conversation: it had grown past 150000 tokens.\n"
    )


def test_verbose_logs_the_request_that_summarizes_the_conversation(
    api_key, customer, caplog
):
    customer(QUESTION, FOLLOW_UP)
    responses = [
        reply(ANSWER, LONG_CONVERSATION),
        summary(),
        reply(ORDER_ANSWER),
        ticket_response(),
    ]

    main(["--verbose", "chat"], client=fake_client(responses, []))

    assert logged_requests(caplog)[1] == (
        "Summary request: 4 input tokens, 2983 read from the cache, 0 written to "
        "the cache, 310 output tokens, 0.0 s"
    )


def test_chat_goes_on_from_the_summary_and_sends_the_policy_again(
    api_key, customer
):
    customer(QUESTION, FOLLOW_UP)
    requests = []
    responses = [
        reply(ANSWER, LONG_CONVERSATION),
        summary(),
        reply(ORDER_ANSWER),
        ticket_response(),
    ]
    client = fake_client(responses, requests)

    main(["chat"], client=client)

    assert sent_messages(requests[2]) == [
        {
            "role": "assistant",
            "content": [COMPACTION_BLOCK],
        },
        {
            "role": "user",
            "content": [
                CACHED_POLICY,
                {"type": "text", "text": FOLLOW_UP},
            ],
        },
    ]
    assert "compact-2026-09-04" in requests[2].headers["anthropic-beta"]


def test_chat_keeps_the_whole_conversation_when_claude_writes_no_summary(
    api_key, customer, capsys
):
    customer(QUESTION, FOLLOW_UP)
    requests = []
    responses = [
        reply(ANSWER, LONG_CONVERSATION),
        summary(stop_reason="end_turn"),
        reply(ORDER_ANSWER),
        ticket_response(),
    ]
    client = fake_client(responses, requests)

    exit_code = main(["chat"], client=client)

    assert exit_code == 0
    assert len(sent_messages(requests[2])) == 3
    assert capsys.readouterr().err.endswith(
        "Conversation not summarized. Claude did not write a summary "
        "(stop_reason: end_turn).\n"
    )


def test_chat_says_when_the_summary_is_cut_off(api_key, customer, capsys):
    customer(QUESTION, FOLLOW_UP)
    responses = [
        reply(ANSWER, LONG_CONVERSATION),
        summary(stop_reason="max_tokens"),
        reply(ORDER_ANSWER),
        ticket_response(),
    ]

    main(["chat"], client=fake_client(responses, []))

    assert capsys.readouterr().err.endswith(
        "Conversation not summarized. The summary was cut off: it reached the "
        "limit of 16000 tokens.\n"
    )


def test_chat_goes_on_when_the_summary_request_fails(api_key, customer, capsys):
    customer(QUESTION, FOLLOW_UP)
    requests = []
    refused = api_error(400, "invalid_request_error", "Bad request.")
    responses = [
        reply(ANSWER, LONG_CONVERSATION),
        refused,
        reply(ORDER_ANSWER),
        ticket_response(),
    ]
    client = fake_client(responses, requests)

    exit_code = main(["chat"], client=client)

    assert exit_code == 0
    assert len(sent_messages(requests[2])) == 3
    assert capsys.readouterr().err.endswith(
        "Conversation not summarized. The API refused the request "
        "(invalid_request_error): Bad request. Request id: req_011HelpdesklyTest\n"
    )


def test_a_failed_reply_ends_the_chat_and_files_the_answered_turns(
    api_key, customer, capsys
):
    customer(QUESTION, FOLLOW_UP, "Thanks!")
    requests = []
    refused = api_error(400, "invalid_request_error", "Bad request.")
    responses = [reply(ANSWER), refused, ticket_response()]
    client = fake_client(responses, requests)

    exit_code = main(["chat"], client=client)

    assert exit_code == 1
    assert len(requests) == 3
    assert sent_messages(requests[2])[0]["content"] == (
        f"<customer_message>\n{QUESTION}\n</customer_message>\n\n"
        f"<reply>\n{ANSWER}\n</reply>"
    )
    assert "The API refused the request" in capsys.readouterr().err