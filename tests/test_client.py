import httpx2
from fakes import (
    ANSWER,
    QUESTION,
    REQUEST_ID,
    api_error,
    claude_response,
    fake_client,
    ticket_response,
)

from helpdeskly.agent.client import has_credentials
from helpdeskly.cli import main


def file_ticket(fake_api, responses, requests):
    """Answer the customer, then file the ticket with these responses of the API."""
    fake_api.reply(claude_response([{"type": "text", "text": ANSWER}]))
    return main(["ask", QUESTION], client=fake_client(responses, requests))


def no_ticket_filed(capsys, reason):
    output = capsys.readouterr()
    return output.out == ANSWER + "\n" and output.err == f"No ticket filed. {reason}\n"


def test_the_client_retries_when_claude_is_overloaded(fake_api, capsys):
    requests = []
    overloaded = api_error(529, "overloaded_error", "Overloaded")

    exit_code = file_ticket(fake_api, [overloaded, ticket_response()], requests)

    assert exit_code == 0
    assert len(requests) == 2


def test_the_client_gives_up_after_three_attempts(fake_api, capsys):
    requests = []
    overloaded = api_error(529, "overloaded_error", "Overloaded")

    exit_code = file_ticket(fake_api, [overloaded] * 3, requests)

    assert exit_code == 1
    assert len(requests) == 3
    assert no_ticket_filed(
        capsys,
        "Claude is not available (overloaded_error). Try again later. "
        f"Request id: {REQUEST_ID}",
    )


def test_the_client_explains_a_rate_limit(fake_api, capsys):
    rate_limited = api_error(429, "rate_limit_error", "Rate limited")

    exit_code = file_ticket(fake_api, [rate_limited] * 3, [])

    assert exit_code == 1
    assert no_ticket_filed(
        capsys,
        "Too many requests for this account. Try again in a minute. "
        f"Request id: {REQUEST_ID}",
    )


def test_the_client_does_not_retry_a_rejected_key(fake_api, capsys):
    requests = []
    rejected = api_error(401, "authentication_error", "invalid x-api-key")

    exit_code = file_ticket(fake_api, [rejected], requests)

    assert exit_code == 1
    assert len(requests) == 1
    assert no_ticket_filed(
        capsys,
        "The API key was rejected. Check ANTHROPIC_API_KEY in .env. "
        f"Request id: {REQUEST_ID}",
    )


def test_the_client_explains_a_refused_request(fake_api, capsys):
    requests = []
    refused = api_error(400, "invalid_request_error", "max_tokens: too large")

    exit_code = file_ticket(fake_api, [refused], requests)

    assert exit_code == 1
    assert len(requests) == 1
    assert no_ticket_filed(
        capsys,
        "The API refused the request (invalid_request_error): max_tokens: too "
        f"large Request id: {REQUEST_ID}",
    )


def test_the_client_gives_up_when_claude_does_not_reply_in_time(fake_api, capsys):
    requests = []

    exit_code = file_ticket(fake_api, [httpx2.ReadTimeout("timed out")] * 3, requests)

    assert exit_code == 1
    assert len(requests) == 3
    assert no_ticket_filed(capsys, "Claude sent nothing for 60 s. Try again later.")


def test_the_client_explains_when_the_api_cannot_be_reached(fake_api, capsys):
    unreachable = httpx2.ConnectError("connection refused")

    exit_code = file_ticket(fake_api, [unreachable] * 3, [])

    assert exit_code == 1
    assert no_ticket_filed(
        capsys, "Could not reach the Anthropic API. Check your internet connection."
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