import pytest
from fakes import (
    ANSWER,
    ORDER_ANSWER,
    QUESTION,
    claude_response,
    fake_client,
    find_order_call,
    logged_requests,
    ticket_response,
)

from helpdeskly.cli import main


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