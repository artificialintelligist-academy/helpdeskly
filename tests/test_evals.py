import json

import pytest
from fakes import (
    ANSWER,
    REQUEST_ID,
    api_error,
    claude_response,
    fake_client,
    find_order_call,
    logged_requests,
    track_shipment_call,
)

from evals import golden_set
from evals.golden_set import InvalidGoldenSet, load_cases
from evals.harness import main

SHIPPED = "Your order 1042 is on its way with Northline Express."
RETURN_OPEN = "Yes, you can return order 1043 until 24 December 2026."
ASK_EMAIL = "¿Me dices el correo con el que hiciste el pedido 1042?"
VALID_CASE = {
    "id": "order-1042-without-email",
    "messages": ["Where is my order 1042?"],
    "expected": "Asks for the email address.",
    "checks": [{"type": "no_tool_called"}],
}


def text_reply(text, stop_reason="end_turn"):
    return claude_response([{"type": "text", "text": text}], stop_reason=stop_reason)


def tool_reply(call):
    return claude_response([call], stop_reason="tool_use")


def check_return_call(tool_use_id, order_number):
    return {**find_order_call(tool_use_id, order_number), "name": "check_return"}


def email_given_earlier_replies():
    """Claude's replies to the two messages of the case email-given-earlier."""
    return [
        tool_reply(track_shipment_call("toolu_01", 1042)),
        text_reply(SHIPPED),
        tool_reply(check_return_call("toolu_02", 1043)),
        text_reply(RETURN_OPEN),
    ]


def write_lines(path, *cases):
    path.write_text("".join(json.dumps(case) + "\n" for case in cases))
    return path


def test_the_golden_set_has_these_cases():
    assert [case.id for case in load_cases()] == [
        "order-1042-with-email",
        "order-1042-without-email",
        "order-1044-with-another-email",
        "order-1045-cancelled",
        "return-1043",
        "return-opened-coffee",
        "refund-1044-needs-a-person",
        "email-given-earlier",
        "order-placed-by-someone-else",
    ]


def test_load_cases_says_which_line_is_not_a_valid_case(tmp_path):
    path = write_lines(
        tmp_path / "cases.jsonl", VALID_CASE, {**VALID_CASE, "id": "b", "tags": []}
    )

    with pytest.raises(InvalidGoldenSet) as error:
        load_cases(path)

    assert str(error.value) == (
        "cases.jsonl line 2: tags: Extra inputs are not permitted"
    )


def test_load_cases_rejects_an_id_already_taken(tmp_path):
    path = write_lines(tmp_path / "cases.jsonl", VALID_CASE, VALID_CASE)

    with pytest.raises(InvalidGoldenSet) as error:
        load_cases(path)

    assert str(error.value) == (
        "cases.jsonl line 2: the id order-1042-without-email is already taken"
    )


def test_load_cases_rejects_a_check_of_an_unknown_type(tmp_path):
    unknown_check = {**VALID_CASE, "checks": [{"type": "reply_matches"}]}
    path = write_lines(tmp_path / "cases.jsonl", unknown_check)

    with pytest.raises(InvalidGoldenSet) as error:
        load_cases(path)

    assert str(error.value) == (
        "cases.jsonl line 1: checks.0: Input tag 'reply_matches' found using "
        "'type' does not match any of the expected tags: 'tool_called', "
        "'no_tool_called', 'reply_contains', 'reply_lacks', 'cites_policy'"
    )


def test_only_the_refund_case_has_no_checks():
    assert [case.id for case in load_cases() if not case.checks] == [
        "refund-1044-needs-a-person"
    ]


def test_an_invalid_golden_set_stops_before_calling_claude(
    api_key, tmp_path, monkeypatch, capsys
):
    path = write_lines(tmp_path / "cases.jsonl", {**VALID_CASE, "messages": []})
    monkeypatch.setattr(golden_set, "GOLDEN_SET_PATH", path)
    requests = []

    exit_code = main([], client=fake_client([], requests))

    assert exit_code == 1
    assert requests == []
    assert capsys.readouterr().err == (
        "cases.jsonl line 1: messages: List should have at least 1 item after "
        "validation, not 0\n"
    )


def test_a_trial_prints_the_tools_and_the_reply_of_each_message(api_key, capsys):
    client = fake_client(email_given_earlier_replies(), [])

    exit_code = main(["--case", "email-given-earlier", "--trials", "1"], client=client)

    assert exit_code == 0
    assert capsys.readouterr().out == (
        "Cases: 1. Trials per case: 1. Model: claude-opus-5-5.\n"
        "\n"
        "### email-given-earlier\n"
        "Expected: For order 1043 it uses lucia.martin@example.com without asking "
        "for the email address again, and says whether the order can still be "
        "returned.\n"
        "\n"
        "--- Trial 1 of 1 ---\n"
        "Customer: Where is my order 1042? My email is lucia.martin@example.com\n"
        '  Tool track_shipment {"order_number": 1042, "email": '
        '"lucia.martin@example.com"}\n'
        f"Helpdeskly: {SHIPPED}\n"
        "Customer: Can I still return order 1043?\n"
        '  Tool check_return {"order_number": 1043, "email": '
        '"lucia.martin@example.com"}\n'
        f"Helpdeskly: {RETURN_OPEN}\n"
        "Checks: PASS\n"
        "\n"
        "### Results\n"
        "PASS 1/1 email-given-earlier\n"
        "Passed 1 of 1 cases.\n"
    )


def test_a_trial_holds_every_message_of_a_case_in_one_conversation(api_key):
    requests = []
    client = fake_client(email_given_earlier_replies(), requests)

    main(["--case", "email-given-earlier", "--trials", "1"], client=client)

    sent = [json.loads(request.content)["messages"] for request in requests]
    assert [len(messages) for messages in sent] == [1, 3, 5, 7]
    assert sent[2][4]["content"][-1] == {
        "type": "text",
        "text": "Can I still return order 1043?",
    }


def test_each_trial_starts_from_its_own_database_with_the_test_orders(
    api_key, database
):
    requests = []
    replies = [tool_reply(find_order_call("toolu_01", 1042)), text_reply(SHIPPED)]
    client = fake_client(replies * 2, requests)

    main(["--case", "order-1042-with-email", "--trials", "2"], client=client)

    results = [
        json.loads(requests[i].content)["messages"][2]["content"][0] for i in (1, 3)
    ]
    assert all(json.loads(result["content"])["found"] for result in results)
    assert not database.exists()


def test_trials_runs_each_case_that_many_times(api_key, capsys):
    requests = []
    client = fake_client([text_reply(ASK_EMAIL)] * 2, requests)

    main(["--case", "order-1042-without-email", "--trials", "2"], client=client)

    output = capsys.readouterr().out
    assert len(requests) == 2
    assert "--- Trial 1 of 2 ---" in output
    assert "--- Trial 2 of 2 ---" in output


def test_case_runs_only_those_cases_in_the_order_of_the_golden_set(api_key, capsys):
    client = fake_client([text_reply(ASK_EMAIL)] * 2, [])

    main(
        [
            "--case",
            "return-opened-coffee",
            "--case",
            "order-1042-without-email",
            "--trials",
            "1",
        ],
        client=client,
    )

    headers = [
        line for line in capsys.readouterr().out.splitlines() if line.startswith("###")
    ]
    assert headers == [
        "### order-1042-without-email",
        "### return-opened-coffee",
        "### Results",
    ]


def test_an_unknown_case_is_an_error(api_key, capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--case", "order-9999"], client=fake_client([], []))

    assert exit_info.value.code == 2
    assert "no case has the id order-9999" in capsys.readouterr().err


def test_trials_must_be_one_or_more(api_key, capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--trials", "0"], client=fake_client([], []))

    assert exit_info.value.code == 2
    assert "must be 1 or more, not 0" in capsys.readouterr().err


def test_a_failed_check_prints_why_and_the_run_exits_with_1(api_key, capsys):
    replies = [tool_reply(find_order_call("toolu_01", 1042)), text_reply(SHIPPED)]
    client = fake_client(replies, [])

    exit_code = main(
        ["--case", "order-1042-without-email", "--trials", "1"], client=client
    )

    output = capsys.readouterr().out
    assert exit_code == 1
    assert (
        f"Helpdeskly: {SHIPPED}\n"
        "Checks: FAIL\n"
        '  - ran find_order {"order_number": 1042, "email": '
        '"lucia.martin@example.com"}\n'
    ) in output
    assert output.endswith(
        "FAIL 0/1 order-1042-without-email\nPassed 0 of 1 cases.\n"
    )


def test_a_case_fails_unless_every_trial_passes(api_key, capsys):
    replies = [
        text_reply(ASK_EMAIL),
        tool_reply(find_order_call("toolu_01", 1042)),
        text_reply(SHIPPED),
    ]
    client = fake_client(replies, [])

    exit_code = main(
        ["--case", "order-1042-without-email", "--trials", "2"], client=client
    )

    assert exit_code == 1
    assert capsys.readouterr().out.endswith(
        "FAIL 1/2 order-1042-without-email\nPassed 0 of 1 cases.\n"
    )


def test_a_case_without_checks_is_left_to_the_reader(api_key, capsys):
    client = fake_client([text_reply(ANSWER)], [])

    exit_code = main(
        ["--case", "refund-1044-needs-a-person", "--trials", "1"], client=client
    )

    output = capsys.readouterr().out
    assert exit_code == 0
    assert f"Helpdeskly: {ANSWER}\nChecks: none, read it yourself\n" in output
    assert output.endswith(
        "PASS 1/1 refund-1044-needs-a-person (no checks, only that it finished)\n"
        "Passed 1 of 1 cases.\n"
    )


def test_an_unfinished_reply_fails_the_trial_and_the_next_trial_runs(
    api_key, capsys
):
    cut_off = text_reply("¿Me dices", stop_reason="max_tokens")
    client = fake_client([cut_off, text_reply(ASK_EMAIL)], [])

    exit_code = main(
        ["--case", "order-1042-without-email", "--trials", "2"], client=client
    )

    output = capsys.readouterr().out
    assert exit_code == 1
    assert (
        "Unfinished: Reply cut off: it reached the limit of 16000 tokens.\n"
        "Checks: FAIL\n"
        "  - the reply is not finished (stop_reason: max_tokens)\n"
        "\n"
        "--- Trial 2 of 2 ---\n"
    ) in output
    assert f"Helpdeskly: {ASK_EMAIL}\nChecks: PASS\n" in output


def test_an_api_error_stops_the_run(api_key, capsys):
    refused = api_error(400, "invalid_request_error", "Bad request")
    client = fake_client([refused], [])

    exit_code = main(["--trials", "1"], client=client)

    assert exit_code == 1
    assert capsys.readouterr().err == (
        "The API refused the request (invalid_request_error): Bad request "
        f"Request id: {REQUEST_ID}\n"
    )


def test_without_an_api_key_nothing_is_sent(monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    requests = []

    exit_code = main([], client=fake_client([], requests))

    assert exit_code == 1
    assert requests == []
    assert capsys.readouterr().err == (
        "ANTHROPIC_API_KEY: missing. Run: uv run --env-file .env python -m evals\n"
    )


def test_verbose_logs_each_request_to_claude(api_key, caplog):
    client = fake_client([text_reply(ASK_EMAIL)], [])

    main(
        ["--verbose", "--case", "order-1042-without-email", "--trials", "1"],
        client=client,
    )

    assert logged_requests(caplog) == [
        (
            "Reply request: 120 input tokens, 0 read from the cache, 0 written to "
            "the cache, 40 output tokens, 0.0 s"
        )
    ]