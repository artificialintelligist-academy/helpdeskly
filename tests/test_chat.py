import io
import json
import re

import pytest
from fake_api import FakeError
from fakes import (
    ANSWER,
    FIRST_CONTENT,
    NEW_ADDRESS,
    ORDER_ANSWER,
    QUESTION,
    TICKET,
    change_address_call,
    claude_response,
    conversation_for_ticket,
    fake_client,
    shop_call,
    ticket_response,
    without_cache_control,
)

from helpdeskly.agent.conversation import COMPACTION_INSTRUCTIONS
from helpdeskly.cli import main
from helpdeskly.db import storage
from helpdeskly.shop.orders import get_order
from helpdeskly.shop.policy import returns_policy_document

FOLLOW_UP = "And when will it arrive? My email is lucia.martin@example.com"
SUMMARY = (
    "Lucia (lucia.martin@example.com, writes in English) asked where order "
    "1042 is. It shipped on 9 December 2026 with Northline Express, tracking "
    "NLX0428193. Nothing is open."
)
LONG_CONVERSATION = {
    "input_tokens": 100000,
    "cache_read_input_tokens": 40000,
    "output_tokens": 10001,
}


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


def summary():
    """Claude's answer to the request that summarizes the conversation."""
    return reply(f"<summary>\n{SUMMARY}\n</summary>")


def conversation(request):
    """The customer's messages and Claude's replies that a request sends.

    Claude Code adds its own system messages between them, and cache marks
    where it likes, which these tests leave out.
    """
    return [
        {
            "role": message["role"],
            "content": message["content"]
            if isinstance(message["content"], str)
            else without_cache_control(message["content"]),
        }
        for message in request["messages"]
        if message["role"] != "system"
    ]


def test_chat_sends_the_whole_conversation_with_each_message(fake_api, customer):
    customer(QUESTION, "", FOLLOW_UP)
    fake_api.reply(reply(ANSWER), reply(ORDER_ANSWER))

    exit_code = main(["chat"], client=fake_client([ticket_response()], []))

    assert exit_code == 0
    assert conversation(fake_api.requests[1]) == [
        {"role": "user", "content": FIRST_CONTENT},
        {"role": "assistant", "content": [{"type": "text", "text": ANSWER}]},
        {"role": "user", "content": [{"type": "text", "text": FOLLOW_UP}]},
    ]


def test_chat_prints_each_reply_after_the_prompt(fake_api, customer, capsys):
    customer(QUESTION, FOLLOW_UP)
    fake_api.reply(reply(ANSWER), reply(ORDER_ANSWER))

    main(["chat"], client=fake_client([ticket_response()], []))

    output = capsys.readouterr()
    assert output.out == f"> {ANSWER}\n> {ORDER_ANSWER}\n> \n"
    assert output.err.startswith("Write exit or press Ctrl+D to end the chat.\n")


def test_chat_ends_when_the_customer_writes_exit(fake_api, customer):
    customer(QUESTION, "Exit", FOLLOW_UP)
    fake_api.reply(reply(ANSWER))

    exit_code = main(["chat"], client=fake_client([ticket_response()], []))

    assert exit_code == 0
    assert len(fake_api.requests) == 1


def test_chat_files_one_ticket_for_the_whole_conversation(
    fake_api, customer, ticket_key
):
    customer(QUESTION, FOLLOW_UP)
    fake_api.reply(reply(ANSWER), reply(ORDER_ANSWER))
    requests = []

    main(["chat"], client=fake_client([ticket_response()], requests))

    [request] = requests
    [message] = json.loads(request.content)["messages"]
    assert message["content"] == conversation_for_ticket(
        ticket_key, (QUESTION, ANSWER), (FOLLOW_UP, ORDER_ANSWER)
    )
    with storage.open_database() as db, db.connection() as conn:
        rows = conn.execute("SELECT question, reply, summary FROM tickets").fetchall()
    assert [tuple(row.values()) for row in rows] == [
        (
            f"{QUESTION}\n\n{FOLLOW_UP}",
            f"{ANSWER}\n\n{ORDER_ANSWER}",
            TICKET["summary"],
        )
    ]


def test_chat_asks_the_customer_to_confirm_between_their_messages(
    fake_api, customer, capsys
):
    main(["seed"])
    capsys.readouterr()
    customer("Please send order 1044 to Calle Mayor 5, 28013 Madrid.", "y", QUESTION)
    fake_api.reply(
        claude_response(
            [shop_call(change_address_call("toolu_01A"))], stop_reason="tool_use"
        ),
        reply("Done."),
        reply(ANSWER),
    )

    main(["chat"], client=fake_client([ticket_response()], []))

    assert capsys.readouterr().out.endswith(
        f"  To:   {NEW_ADDRESS}\nConfirm? [y/N] Done.\n> {ANSWER}\n> \n"
    )
    with storage.open_database() as db, db.connection() as conn:
        assert get_order(conn, 1044).delivery_address == NEW_ADDRESS


def test_chat_without_messages_calls_nobody(fake_api, customer):
    customer()
    requests = []

    exit_code = main(["chat"], client=fake_client([], requests))

    assert exit_code == 0
    assert fake_api.requests == []
    assert requests == []


def test_chat_summarizes_a_long_conversation_before_the_next_reply(
    fake_api, customer, capsys
):
    customer(QUESTION, FOLLOW_UP)
    fake_api.reply(reply(ANSWER, LONG_CONVERSATION), summary(), reply(ORDER_ANSWER))

    exit_code = main(["chat"], client=fake_client([ticket_response()], []))

    assert exit_code == 0
    assert len(fake_api.requests) == 3
    summary_request = conversation(fake_api.requests[1])
    assert summary_request[:2] == [
        {"role": "user", "content": FIRST_CONTENT},
        {"role": "assistant", "content": [{"type": "text", "text": ANSWER}]},
    ]
    assert COMPACTION_INSTRUCTIONS in summary_request[-1]["content"]
    assert (
        "Summarized the conversation: it had grown past 150000 tokens.\n"
        in capsys.readouterr().err
    )


def test_chat_goes_on_from_the_summary_and_sends_the_policy_again(fake_api, customer):
    customer(QUESTION, FOLLOW_UP)
    fake_api.reply(reply(ANSWER, LONG_CONVERSATION), summary(), reply(ORDER_ANSWER))

    main(["chat"], client=fake_client([ticket_response()], []))

    [message] = conversation(fake_api.requests[2])
    assert SUMMARY in message["content"][0]["text"]
    assert message["content"][-2:] == [
        returns_policy_document(),
        {"type": "text", "text": FOLLOW_UP},
    ]
    assert ANSWER not in json.dumps(fake_api.requests[2]["messages"])


def test_chat_keeps_the_whole_conversation_when_the_summary_fails(
    fake_api, customer, capsys, caplog
):
    customer(QUESTION, FOLLOW_UP)
    refused = FakeError(400, "invalid_request_error", "Bad request")
    fake_api.reply(reply(ANSWER, LONG_CONVERSATION), *[refused] * 4)
    fake_api.reply(reply(ORDER_ANSWER))

    exit_code = main(["chat"], client=fake_client([ticket_response()], []))

    assert exit_code == 0
    assert capsys.readouterr().out == f"> {ANSWER}\n> {ORDER_ANSWER}\n> \n"
    assert conversation(fake_api.requests[-1])[:2] == [
        {"role": "user", "content": FIRST_CONTENT},
        {"role": "assistant", "content": [{"type": "text", "text": ANSWER}]},
    ]
    assert caplog.messages[-1].startswith("Conversation not summarized.")


def test_a_failed_reply_ends_the_chat_and_files_the_answered_turns(
    fake_api, customer, capsys, ticket_key
):
    customer(QUESTION, FOLLOW_UP, "Thanks!")
    refused = FakeError(400, "invalid_request_error", "Bad request")
    fake_api.reply(reply(ANSWER), *[refused] * 4)
    requests = []

    exit_code = main(["chat"], client=fake_client([ticket_response()], requests))

    assert exit_code == 1
    [request] = requests
    [message] = json.loads(request.content)["messages"]
    assert message["content"] == conversation_for_ticket(ticket_key, (QUESTION, ANSWER))
    assert capsys.readouterr().err.endswith(
        "The API refused the request. API Error: 400 Bad request\n"
    )


RESUME_LINE = re.compile(
    r"To go on with this conversation later, run: "
    r"helpdeskly chat --resume ([0-9a-f-]{36})\n"
)
UNKNOWN_CONVERSATION = "4b1e9a62-1c1f-4c8e-9d1a-6f0c2a7e5b30"


def chat_once(fake_api, customer, capsys, *lines):
    """Hold a chat with these messages, and return the id to go on with it."""
    customer(*lines)
    fake_api.reply(*[reply(ANSWER)] * len(lines))
    main(["chat"], client=fake_client([ticket_response()], []))
    return RESUME_LINE.search(capsys.readouterr().err).group(1)


def test_chat_ends_saying_how_to_go_on_with_the_conversation(
    fake_api, customer, capsys
):
    customer(QUESTION)
    fake_api.reply(reply(ANSWER))

    main(["chat"], client=fake_client([ticket_response()], []))

    assert RESUME_LINE.fullmatch(capsys.readouterr().err.splitlines(True)[-1])


def test_chat_resume_goes_on_where_the_conversation_was_left(
    fake_api, customer, capsys, tmp_path, monkeypatch
):
    conversation_id = chat_once(fake_api, customer, capsys, QUESTION)
    # The home folder is another one in the sandbox, with the same database.
    monkeypatch.setattr("helpdeskly.agent.conversation.WORK_FOLDER", tmp_path / "sandbox")
    customer(FOLLOW_UP)
    fake_api.reply(reply(ORDER_ANSWER))

    exit_code = main(
        ["chat", "--resume", conversation_id],
        client=fake_client([ticket_response()], []),
    )

    assert exit_code == 0
    assert conversation(fake_api.requests[1]) == [
        {"role": "user", "content": FIRST_CONTENT},
        {"role": "assistant", "content": [{"type": "text", "text": ANSWER}]},
        {"role": "user", "content": [{"type": "text", "text": FOLLOW_UP}]},
    ]
    assert RESUME_LINE.search(capsys.readouterr().err).group(1) == conversation_id


def test_chat_resume_says_when_there_is_no_such_conversation(
    fake_api, customer, capsys
):
    customer(QUESTION)

    exit_code = main(
        ["chat", "--resume", UNKNOWN_CONVERSATION], client=fake_client([], [])
    )

    assert exit_code == 1
    assert capsys.readouterr().err == (
        f"There is no conversation {UNKNOWN_CONVERSATION}. Conversations are "
        "kept for 30 days after their last message.\n"
    )
    assert fake_api.requests == []


def test_chat_forgets_the_conversations_untouched_for_30_days(
    fake_api, customer, capsys
):
    conversation_id = chat_once(fake_api, customer, capsys, QUESTION)
    with storage.open_database() as db, db.connection() as conn:
        conn.execute(
            "UPDATE conversation_entries SET stored_at = now() - interval '31 days'"
        )
    customer(FOLLOW_UP)

    exit_code = main(["chat", "--resume", conversation_id], client=fake_client([], []))

    assert exit_code == 1
    assert capsys.readouterr().err.startswith(
        f"There is no conversation {conversation_id}."
    )


def test_chat_sends_a_message_that_looks_like_a_command_to_claude(fake_api, customer):
    customer(QUESTION, "/clear", FOLLOW_UP)
    fake_api.reply(reply(ANSWER), reply(ANSWER), reply(ORDER_ANSWER))

    main(["chat"], client=fake_client([ticket_response()], []))

    assert conversation(fake_api.requests[2]) == [
        {"role": "user", "content": FIRST_CONTENT},
        {"role": "assistant", "content": [{"type": "text", "text": ANSWER}]},
        {"role": "user", "content": [{"type": "text", "text": "/clear"}]},
        {"role": "assistant", "content": [{"type": "text", "text": ANSWER}]},
        {"role": "user", "content": [{"type": "text", "text": FOLLOW_UP}]},
    ]


def test_chat_reads_no_file_that_the_customer_names(fake_api, customer, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("helpdeskly-secret-line")
    customer(f"What does @{secret} say?")
    fake_api.reply(reply(ANSWER))

    main(["chat"], client=fake_client([ticket_response()], []))

    [request] = fake_api.requests
    assert "helpdeskly-secret-line" not in json.dumps(request)