import httpx2
from fakes import (
    ANSWER,
    QUESTION,
    REQUEST_ID,
    api_error,
    claude_response,
    fake_client,
    message_start,
    server_sent_events,
    ticket_response,
)

from helpdeskly.cli import main
from helpdeskly.client import has_credentials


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


def test_an_api_key_is_credentials(no_credentials, api_key):
    assert has_credentials()


def test_workload_identity_federation_is_credentials_without_a_key(
    no_credentials, tmp_path, monkeypatch
):
    token_file = tmp_path / "identity-token"
    token_file.write_text("eyJhbGciOiJSUzI1NiJ9.e30.c2lnbmF0dXJl")
    monkeypatch.setenv("ANTHROPIC_FEDERATION_RULE_ID", "fdrl_01HelpdesklyCi")
    monkeypatch.setenv(
        "ANTHROPIC_ORGANIZATION_ID", "5f0c6a3e-2b1d-4c8e-9a7f-1d2e3f4a5b6c"
    )
    monkeypatch.setenv("ANTHROPIC_IDENTITY_TOKEN_FILE", str(token_file))

    assert has_credentials()


def test_without_a_key_or_federation_there_are_no_credentials(no_credentials):
    assert not has_credentials()