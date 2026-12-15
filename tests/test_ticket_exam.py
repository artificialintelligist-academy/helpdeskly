import json

import pytest
from fakes import (
    BATCH_ID,
    TICKET,
    api_error,
    batch_response,
    batch_results,
    batch_ticket,
    fake_client,
)

from evals import ticket_exam
from evals.ticket_exam import load_cases, main
from helpdeskly.ticket_writer import Turn, ticket_request

QUESTION = "Where is my order 1042?"
ANSWER = "A person from the team will check order 1042 and reply by email."
ORDER_1042 = {
    "id": "order-1042",
    "turns": [{"question": QUESTION, "reply": ANSWER}],
    "expected": {
        "category": "order",
        "order_numbers": [1042],
        "language": "en",
        "needs_person": True,
    },
}
TWO_ORDERS = {
    "id": "two-orders",
    "turns": [{"question": "Where are orders 1042 and 1043?", "reply": ANSWER}],
    "expected": {
        "category": "shipping",
        "order_numbers": [1042, 1043],
        "language": "en",
        "needs_person": False,
    },
}
TWO_ORDERS_TICKET = {
    **TICKET,
    "category": "shipping",
    "order_numbers": [1043, 1042],
    "needs_person": False,
}


@pytest.fixture
def exam(tmp_path, monkeypatch):
    """Give the ticket exam two cases instead of the real ones."""
    path = tmp_path / "exam.jsonl"
    path.write_text(f"{json.dumps(ORDER_1042)}\n{json.dumps(TWO_ORDERS)}\n")
    monkeypatch.setattr(ticket_exam, "TICKET_EXAM_PATH", path)
    return path


def no_wait(seconds):
    raise AssertionError("an ended batch needs no waiting")


def ended_batch(*results):
    """The API's answers to a batch that ends after one wait with these results.

    The SDK asks about the batch once more before it reads the results.
    """
    ended = batch_response(succeeded=len(results))
    return [
        batch_response("in_progress", processing=len(results)),
        ended,
        ended,
        batch_results(*results),
    ]


def test_the_ticket_exam_has_these_cases():
    assert [case.id for case in load_cases()] == [
        "shipping-1042",
        "shipping-1042-without-email",
        "order-1044-contents",
        "order-1045-cancelled",
        "return-1043",
        "return-opened-coffee",
        "refund-1044",
        "shipping-1044-in-italian",
        "two-orders",
        "order-placed-by-someone-else",
        "other-decaf-in-big-bags",
    ]


def test_the_batch_has_the_ticket_request_of_every_trial(api_key, exam):
    requests = []
    replies = [batch_response("in_progress", processing=4)]
    client = fake_client(replies, requests)

    with pytest.raises(AssertionError):
        main(["--model", "claude-haiku-5-5", "--trials", "2"], client, no_wait)

    sent = json.loads(requests[0].content)["requests"]
    order_1042 = ticket_request([Turn(QUESTION, ANSWER)], "claude-haiku-5-5")
    assert requests[0].url.path == "/v1/messages/batches"
    assert [request["custom_id"] for request in sent] == [
        "order-1042-trial-1",
        "order-1042-trial-2",
        "two-orders-trial-1",
        "two-orders-trial-2",
    ]
    assert sent[0]["params"] == json.loads(json.dumps(order_1042))
    assert "fallbacks" not in sent[0]["params"]


def test_it_asks_about_the_batch_until_it_ends(api_key, exam, capsys):
    requests = []
    waits = []
    replies = [
        batch_response("in_progress", processing=2),
        batch_response("in_progress", processing=2),
        batch_response("in_progress", processing=1, succeeded=1),
        batch_response(succeeded=2),
        batch_response(succeeded=2),
        batch_results(
            batch_ticket("order-1042-trial-1"),
            batch_ticket("two-orders-trial-1", TWO_ORDERS_TICKET),
        ),
    ]
    client = fake_client(replies, requests)

    main(["--trials", "1"], client, waits.append)

    assert waits == [30, 30, 30]
    assert [request.url.path for request in requests[1:4]] == [
        f"/v1/messages/batches/{BATCH_ID}"
    ] * 3
    assert capsys.readouterr().out.startswith(
        "Cases: 2. Trials per case: 1. Model: claude-opus-5-5.\n"
        f"Sent batch {BATCH_ID}. Results usually arrive within the hour.\n"
        "Processed 0 of 2 requests.\n"
        "Processed 1 of 2 requests.\n"
        "\n### order-1042\n"
    )


def test_tickets_like_the_persons_pass_and_cost_half(api_key, exam, capsys):
    results = (
        batch_ticket("order-1042-trial-1"),
        batch_ticket("two-orders-trial-1", TWO_ORDERS_TICKET),
    )
    client = fake_client(ended_batch(*results), [])

    exit_code = main(["--trials", "1"], client, lambda seconds: None)

    assert exit_code == 0
    assert capsys.readouterr().out == (
        "Cases: 2. Trials per case: 1. Model: claude-opus-5-5.\n"
        f"Sent batch {BATCH_ID}. Results usually arrive within the hour.\n"
        "Processed 0 of 2 requests.\n"
        "\n"
        "### order-1042\n"
        "Trial 1: PASS\n"
        "\n"
        "### two-orders\n"
        "Trial 1: PASS\n"
        "\n"
        "### Results\n"
        "PASS 1/1 order-1042\n"
        "PASS 1/1 two-orders\n"
        "Passed 2 of 2 cases.\n"
        "The batch cost $0.0013, $0.0006 per ticket.\n"
    )


def test_results_are_matched_to_their_trial_whatever_their_order(
    api_key, exam, capsys
):
    results = (
        batch_ticket("two-orders-trial-1", TWO_ORDERS_TICKET),
        batch_ticket("order-1042-trial-2"),
        batch_ticket("order-1042-trial-1"),
        batch_ticket("two-orders-trial-2", TWO_ORDERS_TICKET),
    )
    client = fake_client(ended_batch(*results), [])

    exit_code = main(["--trials", "2"], client, lambda seconds: None)

    assert exit_code == 0
    assert "Passed 2 of 2 cases.\n" in capsys.readouterr().out


def test_each_field_unlike_the_persons_fails_the_trial(api_key, exam, capsys):
    wrong = {**TICKET, "order_numbers": [1042, 1042], "language": "es"}
    results = (
        batch_ticket("order-1042-trial-1", wrong),
        batch_ticket("two-orders-trial-1", {**TICKET, "needs_person": True}),
    )
    client = fake_client(ended_batch(*results), [])

    exit_code = main(["--trials", "1"], client, lambda seconds: None)

    output = capsys.readouterr().out
    assert exit_code == 1
    assert (
        "### order-1042\n"
        "Trial 1: FAIL\n"
        "  - order_numbers: [1042, 1042], expected [1042]\n"
        "  - language: es, expected en\n"
        "\n"
        "### two-orders\n"
        "Trial 1: FAIL\n"
        "  - category: order, expected shipping\n"
        "  - order_numbers: [1042], expected [1042, 1043]\n"
        "  - needs_person: True, expected False\n"
    ) in output
    assert "FAIL 0/1 order-1042\nFAIL 0/1 two-orders\nPassed 0 of 2 cases.\n" in (
        output
    )


def test_a_request_that_did_not_succeed_fails_its_trial(api_key, exam, capsys):
    errored = {
        "custom_id": "order-1042-trial-1",
        "result": {
            "type": "errored",
            "error": {
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": "fallbacks: Extra inputs are not permitted",
                },
            },
        },
    }
    expired = {"custom_id": "two-orders-trial-1", "result": {"type": "expired"}}
    client = fake_client(ended_batch(errored, expired), [])

    exit_code = main(["--trials", "1"], client, lambda seconds: None)

    output = capsys.readouterr().out
    assert exit_code == 1
    assert (
        "  - the request failed (invalid_request_error): fallbacks: Extra inputs "
        "are not permitted\n"
    ) in output
    assert "  - the request was expired\n" in output
    assert "The batch cost $0.0000, $0.0000 per ticket.\n" in output


def test_a_declined_ticket_fails_its_trial(api_key, exam, capsys):
    results = (
        batch_ticket("order-1042-trial-1", stop_reason="refusal"),
        batch_ticket("two-orders-trial-1", TWO_ORDERS_TICKET),
    )
    client = fake_client(ended_batch(*results), [])

    exit_code = main(["--trials", "1"], client, lambda seconds: None)

    assert exit_code == 1
    assert (
        "Trial 1: FAIL\n"
        "  - Claude did not finish the ticket (stop_reason: refusal).\n"
    ) in capsys.readouterr().out


def test_stopping_the_wait_cancels_the_batch(api_key, exam, capsys):
    requests = []
    replies = [batch_response("in_progress", processing=2), batch_response("canceling")]
    client = fake_client(replies, requests)

    def interrupt(seconds):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        main(["--trials", "1"], client, interrupt)

    assert requests[1].method == "POST"
    assert requests[1].url.path == f"/v1/messages/batches/{BATCH_ID}/cancel"
    assert capsys.readouterr().out.endswith(f"Cancelled batch {BATCH_ID}.\n")


def test_an_api_error_stops_the_exam(api_key, exam, capsys):
    refused = api_error(400, "invalid_request_error", "Bad request")
    client = fake_client([refused], [])

    exit_code = main(["--trials", "1"], client, no_wait)

    assert exit_code == 1
    assert "The API refused the request (invalid_request_error)" in (
        capsys.readouterr().err
    )


def test_without_credentials_no_batch_is_sent(no_credentials, exam, capsys):
    requests = []

    exit_code = main([], fake_client([], requests), no_wait)

    assert exit_code == 1
    assert requests == []
    assert capsys.readouterr().err == (
        "No credentials for the Anthropic API. "
        "Run: uv run --env-file .env python -m evals.ticket_exam\n"
    )