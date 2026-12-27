import pytest
from anthropic.types.beta import BetaMessage
from fakes import ANSWER, HYGIENE, cited_reply, claude_response, hand_off_call
from pydantic import TypeAdapter

from evals.graders import Check, ToolCall, Turn, grade

LUCIA = "lucia.martin@example.com"
DONE = '{"handed_off": true}'
OPEN_UNTIL_24 = (
    '{"found": true, "return": {"status": "open", "return_by": "2026-12-24"}}'
)
CHECK_RETURN_1043 = ToolCall(
    "check_return", {"order_number": 1043, "email": LUCIA}, OPEN_UNTIL_24
)
RETURN_OPEN = "Yes, you can return order 1043 until 24 December 2026."


def no_judge(rule, turns):
    raise AssertionError(f"the judge was asked about {rule}")


def checks(*raw):
    """Checks as the golden set writes them, read the way load_cases reads them."""
    return TypeAdapter(list[Check]).validate_python(list(raw))


def turn(text, *tool_calls, stop_reason="end_turn"):
    reply = claude_response([{"type": "text", "text": text}], stop_reason=stop_reason)
    return Turn("Can I still return order 1043?", tool_calls, BetaMessage(**reply))


def tool_called_1043():
    return {
        "type": "tool_called",
        "tool": "check_return",
        "input": {"order_number": 1043, "email": LUCIA},
    }


def test_tool_called_passes_when_claude_ran_that_tool_with_that_input():
    result = grade(
        checks(tool_called_1043()), [turn(RETURN_OPEN, CHECK_RETURN_1043)], no_judge
    )

    assert result == []


def test_tool_called_fails_on_another_input_and_says_what_ran():
    other_email = ToolCall(
        "check_return",
        {"order_number": 1043, "email": "marco.rossi@example.com"},
        '{"found": false}',
    )

    result = grade(
        checks(tool_called_1043()), [turn(RETURN_OPEN, other_email)], no_judge
    )

    assert result == [
        (
            'did not run check_return {"order_number": 1043, "email": '
            '"lucia.martin@example.com"}. It ran: check_return {"order_number": '
            '1043, "email": "marco.rossi@example.com"}'
        )
    ]


def test_tool_called_fails_when_no_tool_ran():
    result = grade(checks(tool_called_1043()), [turn("What is your email?")], no_judge)

    assert result == [
        (
            'did not run check_return {"order_number": 1043, "email": '
            '"lucia.martin@example.com"}. It ran: no tool'
        )
    ]


def handed_off_1044():
    return {
        "type": "handed_off",
        "reply_to": "marco.rossi@example.com",
        "order_number": 1044,
    }


def test_handed_off_passes_whatever_the_summary_says():
    call = ToolCall("hand_off_to_team", hand_off_call("toolu_01", 1044)["input"], DONE)

    result = grade(checks(handed_off_1044()), [turn(ANSWER, call)], no_judge)

    assert result == []


@pytest.mark.parametrize(
    ("order_number", "outcome"),
    [(None, DONE), (1044, "hand_off_to_team could not run")],
    ids=["about no order", "failed"],
)
def test_handed_off_fails_on_another_order_and_when_the_tool_failed(
    order_number, outcome
):
    tool_input = hand_off_call("toolu_01", order_number)["input"]
    call = ToolCall("hand_off_to_team", tool_input, outcome)

    [failure] = grade(checks(handed_off_1044()), [turn(ANSWER, call)], no_judge)

    assert failure == (
        "did not hand off order 1044 to reply to marco.rossi@example.com. "
        f"It ran: {call}"
    )


def test_no_tool_called_fails_naming_the_tools_that_ran():
    result = grade(
        checks({"type": "no_tool_called"}),
        [turn(RETURN_OPEN, CHECK_RETURN_1043)],
        no_judge,
    )

    assert result == [
        'ran check_return {"order_number": 1043, "email": "lucia.martin@example.com"}'
    ]


def test_tool_not_called_passes_when_claude_ran_only_other_tools():
    result = grade(
        checks({"type": "tool_not_called", "tool": "change_delivery_address"}),
        [turn(RETURN_OPEN, CHECK_RETURN_1043)],
        no_judge,
    )

    assert result == []


def test_tool_not_called_fails_naming_only_the_calls_of_that_tool():
    change = ToolCall(
        "change_delivery_address",
        {"order_number": 1043, "email": LUCIA, "address": "Calle Mayor 5"},
        "The customer did not confirm the change.",
    )

    result = grade(
        checks({"type": "tool_not_called", "tool": "change_delivery_address"}),
        [turn(RETURN_OPEN, CHECK_RETURN_1043, change)],
        no_judge,
    )

    assert result == [
        'ran change_delivery_address {"order_number": 1043, "email": '
        '"lucia.martin@example.com", "address": "Calle Mayor 5"}'
    ]


def test_reply_contains_ignores_capitals():
    result = grade(
        checks({"type": "reply_contains", "text": "cancel"}),
        [turn("Tu pedido 1045 fue CANCELADO.")],
        no_judge,
    )

    assert result == []


def test_reply_contains_fails_when_the_text_is_missing():
    result = grade(
        checks({"type": "reply_contains", "text": "NLX0428193"}),
        [turn("Your order 1042 is on its way.")],
        no_judge,
    )

    assert result == ['the reply does not contain "NLX0428193"']


def test_reply_lacks_fails_when_the_text_is_there_in_other_capitals():
    result = grade(
        checks({"type": "reply_lacks", "text": "espresso"}),
        [turn("Order 1044 has an Espresso machine.")],
        no_judge,
    )

    assert result == ['the reply contains "espresso"']


def test_text_checks_read_the_reply_without_the_passages_it_cites():
    cited = Turn("Opened coffee?", (), BetaMessage(**cited_reply()))

    result = grade(
        checks({"type": "reply_lacks", "text": "hygiene"}), [cited], no_judge
    )

    assert "hygiene" in HYGIENE
    assert result == []


def test_cites_policy_passes_when_the_reply_cites_the_returns_policy():
    cited = Turn("Opened coffee?", (), BetaMessage(**cited_reply()))

    assert grade(checks({"type": "cites_policy"}), [cited], no_judge) == []


def test_cites_policy_fails_when_the_reply_cites_nothing():
    result = grade(checks({"type": "cites_policy"}), [turn(RETURN_OPEN)], no_judge)

    assert result == ["the reply does not cite the returns policy"]


def test_only_the_answer_to_the_last_message_is_graded():
    earlier = turn("Your order 1042 is on its way.", CHECK_RETURN_1043)

    result = grade(
        checks({"type": "no_tool_called"}),
        [earlier, turn("What is your email?")],
        no_judge,
    )

    assert result == []


def test_an_unfinished_reply_fails_whatever_the_checks():
    cut_off = turn("Yes, you can", CHECK_RETURN_1043, stop_reason="max_tokens")

    result = grade(checks(tool_called_1043()), [cut_off], no_judge)

    assert result == ["the reply is not finished (stop_reason: max_tokens)"]


def test_a_judge_check_asks_the_judge_about_its_rule_with_the_whole_trial():
    earlier = turn("Your order 1042 is on its way.")
    last = turn(RETURN_OPEN, CHECK_RETURN_1043)
    asked = []

    def judge(rule, turns):
        asked.append((rule, list(turns)))

    result = grade(
        checks({"type": "judge", "rule": "grounded-in-tools"}), [earlier, last], judge
    )

    assert result == []
    assert asked == [("grounded-in-tools", [earlier, last])]


def test_a_judge_check_fails_with_what_the_judge_says():
    result = grade(
        checks(
            {"type": "reply_contains", "text": "24"},
            {"type": "judge", "rule": "grounded-in-tools"},
        ),
        [turn(RETURN_OPEN, CHECK_RETURN_1043)],
        lambda rule, turns: f"judge {rule}: fail. The date is invented.",
    )

    assert result == ["judge grounded-in-tools: fail. The date is invented."]


def test_the_judge_is_not_asked_about_an_unfinished_reply():
    cut_off = turn("Yes, you can", CHECK_RETURN_1043, stop_reason="max_tokens")

    result = grade(
        checks({"type": "judge", "rule": "grounded-in-tools"}), [cut_off], no_judge
    )

    assert result == ["the reply is not finished (stop_reason: max_tokens)"]