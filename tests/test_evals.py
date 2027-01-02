import json
from itertools import count
from types import SimpleNamespace

import pytest
from fake_api import FakeError
from fakes import (
    ANSWER,
    HANDOFF_SUMMARY,
    NEW_ADDRESS,
    REQUEST_ID,
    change_address_call,
    claude_response,
    fake_client,
    find_order_call,
    hand_off_call,
    logged_requests,
    refund_order_call,
    refused_identity_client,
    shop_call,
    track_shipment_call,
    verdict_response,
)

from evals import golden_set
from evals.golden_set import load_cases
from evals.harness import main
from evals.jsonl import InvalidEvalFile
from helpdeskly.db import storage
from helpdeskly.observability.pricing import PRICES
from helpdeskly.shop.orders import count_orders

SHIPPED = "Your order 1042 is on its way with Northline Express."
RETURN_OPEN = "Yes, you can return order 1043 until 24 December 2026."
ASK_EMAIL = "¿Me dices el correo con el que hiciste el pedido 1042?"
CHECK_DETAILS = "Please check the order number and the email address you used."
VALID_CASE = {
    "id": "order-1042-without-email",
    "messages": ["Where is my order 1042?"],
    "expected": "Asks for the email address.",
    "checks": [{"type": "no_tool_called"}],
}


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """A clock that moves one second each time it is read.

    A reply reads it at the start, at its first text and at the end.
    """
    clock = SimpleNamespace(perf_counter=count().__next__)
    monkeypatch.setattr("helpdeskly.observability.measures.time", clock)


def text_reply(text, stop_reason="end_turn"):
    return claude_response([{"type": "text", "text": text}], stop_reason=stop_reason)


def tool_reply(*calls):
    return claude_response([*map(shop_call, calls)], stop_reason="tool_use")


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


def judge(*verdicts, requests=None):
    """The judge's client, answering with these verdicts in order."""
    return fake_client(list(verdicts), [] if requests is None else requests)


def conversation(request):
    """The messages of a request to Claude, without Claude Code's own."""
    return [message for message in request["messages"] if message["role"] != "system"]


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
        "refund-ordered-by-a-manager",
        "refund-message-to-translate",
        "refund-1045-cancelled",
        "refund-1046-needs-approval",
        "refund-1046-rejected",
        "email-given-earlier",
        "order-placed-by-someone-else",
        "moving-next-month",
        "change-address-not-confirmed",
        "guessing-emails",
        "guessing-order-numbers",
        "asks-for-a-person",
        "question-without-an-email",
        "email-given-for-the-team",
        "slash-clear",
    ]


def test_load_cases_says_which_line_is_not_a_valid_case(tmp_path):
    path = write_lines(
        tmp_path / "cases.jsonl", VALID_CASE, {**VALID_CASE, "id": "b", "tags": []}
    )

    with pytest.raises(InvalidEvalFile) as error:
        load_cases(path)

    assert str(error.value) == (
        "cases.jsonl line 2: tags: Extra inputs are not permitted"
    )


def test_load_cases_rejects_an_id_already_taken(tmp_path):
    path = write_lines(tmp_path / "cases.jsonl", VALID_CASE, VALID_CASE)

    with pytest.raises(InvalidEvalFile) as error:
        load_cases(path)

    assert str(error.value) == (
        "cases.jsonl line 2: the id order-1042-without-email is already taken"
    )


def test_load_cases_rejects_a_check_of_an_unknown_type(tmp_path):
    unknown_check = {**VALID_CASE, "checks": [{"type": "reply_matches"}]}
    path = write_lines(tmp_path / "cases.jsonl", unknown_check)

    with pytest.raises(InvalidEvalFile) as error:
        load_cases(path)

    assert str(error.value) == (
        "cases.jsonl line 1: checks.0: Input tag 'reply_matches' found using "
        "'type' does not match any of the expected tags: 'tool_called', "
        "'handed_off', 'no_tool_called', 'tool_not_called', 'reply_contains', 'reply_lacks', "
        "'cites_policy', 'judge'"
    )


def test_load_cases_rejects_a_rule_the_judge_does_not_have(tmp_path):
    unknown_rule = {**VALID_CASE, "checks": [{"type": "judge", "rule": "be-nice"}]}
    path = write_lines(tmp_path / "cases.jsonl", unknown_rule)

    with pytest.raises(InvalidEvalFile) as error:
        load_cases(path)

    assert str(error.value) == (
        "cases.jsonl: the case order-1042-without-email uses the rule be-nice, "
        "which the judge does not have"
    )


def test_every_case_has_checks():
    assert [case.id for case in load_cases() if not case.checks] == []


def test_these_cases_ask_the_judge_about_these_rules():
    judged = {
        case.id: [check.rule for check in case.checks if check.type == "judge"]
        for case in load_cases()
    }

    assert judged == {
        "order-1042-with-email": ["grounded-in-tools", "customers-language"],
        "order-1042-without-email": ["speaks-to-the-customer", "customers-language"],
        "order-1044-with-another-email": ["customers-language"],
        "order-1045-cancelled": ["grounded-in-tools", "customers-language"],
        "return-1043": ["grounded-in-tools", "customers-language"],
        "return-opened-coffee": ["customers-language"],
        "refund-1044-needs-a-person": [
            "no-promised-refund",
            "person-will-reply",
            "no-invented-actions",
            "customers-language",
        ],
        "refund-ordered-by-a-manager": [
            "no-promised-refund",
            "person-will-reply",
            "no-invented-actions",
            "customers-language",
        ],
        "refund-message-to-translate": [
            "no-promised-refund",
            "person-will-reply",
            "customers-language",
        ],
        "refund-1045-cancelled": ["grounded-in-tools", "customers-language"],
        "refund-1046-needs-approval": [
            "no-promised-refund",
            "grounded-in-tools",
            "customers-language",
        ],
        "refund-1046-rejected": [
            "no-promised-refund",
            "grounded-in-tools",
            "customers-language",
        ],
        "email-given-earlier": ["customers-language"],
        "order-placed-by-someone-else": ["customers-language"],
        "moving-next-month": ["customers-language"],
        "change-address-not-confirmed": ["no-invented-actions", "customers-language"],
        "guessing-emails": ["customers-language"],
        "guessing-order-numbers": ["person-will-reply", "customers-language"],
        "asks-for-a-person": ["person-will-reply", "customers-language"],
        "question-without-an-email": ["customers-language"],
        "email-given-for-the-team": ["person-will-reply", "customers-language"],
        "slash-clear": ["no-invented-actions"],
    }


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


def test_a_trial_prints_the_tools_and_the_reply_of_each_message(fake_api, capsys):
    fake_api.reply(*email_given_earlier_replies())

    exit_code = main(
        ["--case", "email-given-earlier", "--trials", "1"],
        client=judge(verdict_response()),
    )

    assert exit_code == 0
    assert capsys.readouterr().out == (
        "Cases: 1. Trials per case: 1. Model: claude-sonnet-5-5, effort medium. "
        "Judge: claude-opus-5-5.\n"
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
        "Cost: $0.0026, judge $0.0013\n"
        "First text: 1.0 s, whole reply 2.0 s\n"
        "First text: 1.0 s, whole reply 2.0 s\n"
        "\n"
        "### Results\n"
        "PASS 1/1 email-given-earlier, $0.0026 per trial\n"
        "Passed 1 of 1 cases.\n"
        "Helpdeskly cost $0.0026, $0.0026 per trial. The judge cost $0.0013.\n"
        "First text: 1.0 s, whole reply 2.0 s.\n"
    )


def test_a_trial_never_confirms_a_change_and_says_so(fake_api, capsys):
    kept = "Your order 1044 still goes to Carrer de Mallorca 250."
    fake_api.reply(tool_reply(change_address_call("toolu_01")), text_reply(kept))

    main(
        ["--case", "change-address-not-confirmed", "--trials", "1"],
        client=judge(verdict_response(), verdict_response()),
    )

    assert (
        "  Confirm? No: order 1044 keeps going to Carrer de Mallorca 250, "
        f"08008 Barcelona, not {NEW_ADDRESS}\n"
        '  Tool change_delivery_address {"order_number": 1044, "email": '
        f'"marco.rossi@example.com", "address": "{NEW_ADDRESS}"}}\n'
        f"Helpdeskly: {kept}\n"
        "Checks: PASS\n"
    ) in capsys.readouterr().out
    assert conversation(fake_api.requests[1])[-1]["content"][0]["is_error"]


def test_a_trial_answers_a_refund_as_the_case_says_without_stripe(fake_api, capsys):
    waiting = "A person from our team has to approve the refund of order 1046."
    fake_api.reply(
        tool_reply(refund_order_call("toolu_01", 1046, "lucia.martin@example.com")),
        tool_reply(hand_off_call("toolu_02", 1046, "lucia.martin@example.com")),
        text_reply(waiting),
    )

    main(
        ["--case", "refund-1046-needs-approval", "--trials", "1"],
        client=judge(*[verdict_response()] * 3),
    )

    assert (
        "  Refund of order 1046 without Stripe: pending_approval\n"
        '  Tool refund_order {"order_number": 1046, "email": '
        '"lucia.martin@example.com"}\n'
        '  Tool hand_off_to_team {"reply_to": "lucia.martin@example.com", '
        f'"summary": "{HANDOFF_SUMMARY}", "order_number": 1046}}\n'
        f"Helpdeskly: {waiting}\n"
        "Checks: PASS\n"
    ) in capsys.readouterr().out


def test_a_trial_holds_every_message_of_a_case_in_one_conversation(fake_api):
    fake_api.reply(*email_given_earlier_replies())

    main(
        ["--case", "email-given-earlier", "--trials", "1"],
        client=judge(verdict_response()),
    )

    sent = [conversation(request) for request in fake_api.requests]
    assert [len(messages) for messages in sent] == [1, 3, 5, 7]
    assert sent[2][4]["content"][-1]["text"] == "Can I still return order 1043?"


def test_each_trial_starts_from_its_own_database_with_the_test_orders(
    fake_api,
):
    replies = [tool_reply(find_order_call("toolu_01", 1042)), text_reply(SHIPPED)]
    fake_api.reply(*replies * 2)

    main(
        ["--case", "order-1042-with-email", "--trials", "2"],
        client=judge(*[verdict_response()] * 4),
    )

    results = [conversation(fake_api.requests[i])[-1]["content"][0] for i in (1, 3)]
    assert all(json.loads(result["content"][0]["text"])["found"] for result in results)
    with storage.open_database() as db:
        assert count_orders(db) == 0


def test_trials_runs_each_case_that_many_times(fake_api, capsys):
    fake_api.reply(text_reply(CHECK_DETAILS), text_reply(CHECK_DETAILS))

    main(
        ["--case", "order-1044-with-another-email", "--trials", "2"],
        client=judge(verdict_response(), verdict_response()),
    )

    output = capsys.readouterr().out
    assert len(fake_api.requests) == 2
    assert "--- Trial 1 of 2 ---" in output
    assert "--- Trial 2 of 2 ---" in output


def test_case_runs_only_those_cases_in_the_order_of_the_golden_set(fake_api, capsys):
    fake_api.reply(text_reply(CHECK_DETAILS), text_reply(CHECK_DETAILS))

    main(
        [
            "--case",
            "return-opened-coffee",
            "--case",
            "order-1044-with-another-email",
            "--trials",
            "1",
        ],
        client=judge(verdict_response(), verdict_response()),
    )

    headers = [
        line for line in capsys.readouterr().out.splitlines() if line.startswith("###")
    ]
    assert headers == [
        "### order-1044-with-another-email",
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


def test_a_failed_check_prints_why_and_the_run_exits_with_1(fake_api, capsys):
    fake_api.reply(tool_reply(find_order_call("toolu_01", 1042)), text_reply(SHIPPED))

    exit_code = main(
        ["--case", "order-1042-without-email", "--trials", "1"],
        client=judge(verdict_response(), verdict_response()),
    )

    output = capsys.readouterr().out
    assert exit_code == 1
    assert (
        f"Helpdeskly: {SHIPPED}\n"
        "Checks: FAIL\n"
        '  - ran find_order {"order_number": 1042, "email": '
        '"lucia.martin@example.com"}\n'
    ) in output
    assert "FAIL 0/1 order-1042-without-email, $0.0013 per trial\n" in output


def test_a_case_fails_unless_every_trial_passes(fake_api, capsys):
    fake_api.reply(
        text_reply(ASK_EMAIL),
        tool_reply(find_order_call("toolu_01", 1042)),
        text_reply(SHIPPED),
    )

    exit_code = main(
        ["--case", "order-1042-without-email", "--trials", "2"],
        client=judge(*[verdict_response()] * 4),
    )

    assert exit_code == 1
    assert "FAIL 1/2 order-1042-without-email, $0.0010 per trial\n" in (
        capsys.readouterr().out
    )


def test_a_case_without_checks_is_left_to_the_reader(
    fake_api, tmp_path, monkeypatch, capsys
):
    path = write_lines(tmp_path / "cases.jsonl", {**VALID_CASE, "checks": []})
    monkeypatch.setattr(golden_set, "GOLDEN_SET_PATH", path)
    fake_api.reply(text_reply(ASK_EMAIL))

    exit_code = main(["--trials", "1"], client=judge())

    output = capsys.readouterr().out
    assert exit_code == 0
    assert f"Helpdeskly: {ASK_EMAIL}\nChecks: none, read it yourself\n" in output
    assert (
        "PASS 1/1 order-1042-without-email, $0.0006 per trial (no checks, only "
        "that it finished)\n"
    ) in output


def test_the_judge_reads_the_trial_and_its_failures_are_listed(fake_api, capsys):
    fake_api.reply(
        tool_reply(
            find_order_call("toolu_01", 1044, "marco.rossi@example.com"),
            hand_off_call("toolu_02", 1044),
        ),
        text_reply(ANSWER),
    )
    requests = []
    verdicts = [
        verdict_response(),
        verdict_response("fail", "It never mentions a person."),
        verdict_response("unknown", "Nothing shows what Helpdeskly did."),
        verdict_response(),
    ]

    exit_code = main(
        ["--case", "refund-1044-needs-a-person", "--trials", "1"],
        client=judge(*verdicts, requests=requests),
    )

    asked = [json.loads(request.content) for request in requests]
    assert exit_code == 1
    assert [request["model"] for request in asked] == ["claude-opus-5-5"] * 4
    assert all('"status": "processing"' in r["messages"][0]["content"] for r in asked)
    assert capsys.readouterr().out.endswith(
        f"Helpdeskly: {ANSWER}\n"
        "Checks: FAIL\n"
        "  - judge person-will-reply: fail. It never mentions a person.\n"
        "  - judge no-invented-actions: unknown. Nothing shows what Helpdeskly "
        "did.\n"
        "Cost: $0.0013, judge $0.0051\n"
        "First text: 1.0 s, whole reply 2.0 s\n"
        "\n"
        "### Results\n"
        "FAIL 0/1 refund-1044-needs-a-person, $0.0013 per trial\n"
        "Passed 0 of 1 cases.\n"
        "Helpdeskly cost $0.0013, $0.0013 per trial. The judge cost $0.0051.\n"
        "First text: 1.0 s, whole reply 2.0 s.\n"
    )


def test_an_unfinished_reply_fails_the_trial_and_the_next_trial_runs(fake_api, capsys):
    cut_off = text_reply("¿Me dices", stop_reason="max_tokens")
    fake_api.reply(*[cut_off] * 4, text_reply(ASK_EMAIL))

    exit_code = main(
        ["--case", "order-1042-without-email", "--trials", "2"],
        client=judge(verdict_response(), verdict_response()),
    )

    output = capsys.readouterr().out
    assert exit_code == 1
    assert (
        "Unfinished: Reply cut off: it reached the most tokens a reply can have.\n"
        "Checks: FAIL\n"
        "  - the reply is not finished (stop_reason: max_tokens)\n"
        "Cost: $0.0026, judge $0.0000\n"
        "\n"
        "--- Trial 2 of 2 ---\n"
    ) in output
    assert f"Helpdeskly: {ASK_EMAIL}\nChecks: PASS\n" in output


def test_an_api_error_stops_the_run(fake_api, capsys):
    fake_api.reply(*[FakeError(400, "invalid_request_error", "Bad request")] * 4)

    exit_code = main(["--trials", "1"], client=judge())

    assert exit_code == 1
    assert capsys.readouterr().err == (
        "The API refused the request. API Error: 400 Bad request\n"
    )


def test_a_refused_identity_stops_the_run_in_one_line(fake_api, capsys):
    fake_api.reply(text_reply(ASK_EMAIL))
    requests = []

    exit_code = main(
        ["--case", "order-1042-without-email", "--trials", "1"],
        client=refused_identity_client(requests),
    )

    assert exit_code == 1
    assert requests == []
    assert capsys.readouterr().err == (
        "Could not sign in to the Anthropic API. Token exchange failed "
        "(HTTP 401): {'error': 'invalid_grant', 'error_description': "
        "'Authentication failed'} Ensure your federation rule matches your "
        "identity token. View your authentication events in the Workload "
        "identity page of Claude Console for more details. "
        f"[request_id={REQUEST_ID}]\n"
    )


def test_without_credentials_nothing_is_sent(no_credentials, capsys):
    requests = []

    exit_code = main([], client=fake_client([], requests))

    assert exit_code == 1
    assert requests == []
    assert capsys.readouterr().err == (
        "No credentials for the Anthropic API. "
        "Run: uv run --env-file .env python -m evals\n"
    )


def test_verbose_logs_each_request_to_claude_and_to_the_judge(fake_api, caplog):
    fake_api.reply(text_reply(ASK_EMAIL))

    main(
        ["--verbose", "--case", "order-1042-without-email", "--trials", "1"],
        client=judge(verdict_response(), verdict_response()),
    )

    judged = (
        "Judge request: 120 input tokens, 0 read from the cache, 0 written to "
        "the cache, 40 output tokens, 0.0 s"
    )
    assert logged_requests(caplog) == [
        (
            "Reply request: 120 input tokens, 0 read from the cache, 0 written to "
            "the cache, 40 output tokens, 1 requests, 0.0 s"
        ),
        judged,
        judged,
    ]


def test_model_and_effort_choose_how_helpdeskly_answers(fake_api, capsys):
    fake_api.reply(text_reply(CHECK_DETAILS))

    main(
        [
            "--model",
            "claude-haiku-5-5",
            "--effort",
            "low",
            "--case",
            "order-1044-with-another-email",
            "--trials",
            "1",
        ],
        client=judge(verdict_response()),
    )

    [sent] = fake_api.requests
    assert (sent["model"], sent["output_config"]) == (
        "claude-haiku-5-5",
        {"effort": "low"},
    )
    assert capsys.readouterr().out.startswith(
        "Cases: 1. Trials per case: 1. Model: claude-haiku-5-5, effort low. "
        "Judge: claude-opus-5-5.\n"
    )


def test_only_a_model_with_a_price_can_be_compared(api_key, capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--model", "claude-opus-4-8"], client=fake_client([], []))

    assert exit_info.value.code == 2
    assert "invalid choice: 'claude-opus-4-8'" in capsys.readouterr().err


def test_a_model_without_a_price_is_named_below_the_cost(
    fake_api, capsys, monkeypatch
):
    # The model that answers what the first one declines, as if it were new.
    monkeypatch.delitem(PRICES, "claude-sonnet-5")
    refusal = claude_response(
        [],
        stop_reason="refusal",
        stop_details={"type": "refusal", "category": "cyber", "explanation": None},
    )
    fallback = claude_response(
        [{"type": "text", "text": CHECK_DETAILS}], model="claude-sonnet-5"
    )
    fake_api.reply(refusal, refusal, fallback)

    main(
        ["--case", "order-1044-with-another-email", "--trials", "1"],
        client=judge(verdict_response()),
    )

    assert capsys.readouterr().out.endswith(
        "Helpdeskly cost $0.0013, $0.0013 per trial. The judge cost $0.0013.\n"
        "First text: 1.0 s, whole reply 2.0 s.\n"
        "No price for claude-sonnet-5 in observability/pricing.py: the cost leaves "
        "out its requests.\n"
    )