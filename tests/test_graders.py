from anthropic.types.beta import BetaMessage
from fakes import HYGIENE, cited_reply, claude_response
from pydantic import TypeAdapter

from evals.graders import Check, ToolCall, Turn, grade

LUCIA = "lucia.martin@example.com"
CHECK_RETURN_1043 = ToolCall("check_return", {"order_number": 1043, "email": LUCIA})
RETURN_OPEN = "Yes, you can return order 1043 until 24 December 2026."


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
    result = grade(checks(tool_called_1043()), [turn(RETURN_OPEN, CHECK_RETURN_1043)])

    assert result == []


def test_tool_called_fails_on_another_input_and_says_what_ran():
    other_email = ToolCall(
        "check_return", {"order_number": 1043, "email": "marco.rossi@example.com"}
    )

    result = grade(checks(tool_called_1043()), [turn(RETURN_OPEN, other_email)])

    assert result == [
        (
            'did not run check_return {"order_number": 1043, "email": '
            '"lucia.martin@example.com"}. It ran: check_return {"order_number": '
            '1043, "email": "marco.rossi@example.com"}'
        )
    ]


def test_tool_called_fails_when_no_tool_ran():
    result = grade(checks(tool_called_1043()), [turn("What is your email?")])

    assert result == [
        (
            'did not run check_return {"order_number": 1043, "email": '
            '"lucia.martin@example.com"}. It ran: no tool'
        )
    ]


def test_no_tool_called_fails_naming_the_tools_that_ran():
    result = grade(
        checks({"type": "no_tool_called"}), [turn(RETURN_OPEN, CHECK_RETURN_1043)]
    )

    assert result == [
        'ran check_return {"order_number": 1043, "email": "lucia.martin@example.com"}'
    ]


def test_reply_contains_ignores_capitals():
    result = grade(
        checks({"type": "reply_contains", "text": "cancel"}),
        [turn("Tu pedido 1045 fue CANCELADO.")],
    )

    assert result == []


def test_reply_contains_fails_when_the_text_is_missing():
    result = grade(
        checks({"type": "reply_contains", "text": "NLX0428193"}),
        [turn("Your order 1042 is on its way.")],
    )

    assert result == ['the reply does not contain "NLX0428193"']


def test_reply_lacks_fails_when_the_text_is_there_in_other_capitals():
    result = grade(
        checks({"type": "reply_lacks", "text": "espresso"}),
        [turn("Order 1044 has an Espresso machine.")],
    )

    assert result == ['the reply contains "espresso"']


def test_text_checks_read_the_reply_without_the_passages_it_cites():
    cited = Turn("Opened coffee?", (), BetaMessage(**cited_reply()))

    result = grade(checks({"type": "reply_lacks", "text": "hygiene"}), [cited])

    assert "hygiene" in HYGIENE
    assert result == []


def test_cites_policy_passes_when_the_reply_cites_the_returns_policy():
    cited = Turn("Opened coffee?", (), BetaMessage(**cited_reply()))

    assert grade(checks({"type": "cites_policy"}), [cited]) == []


def test_cites_policy_fails_when_the_reply_cites_nothing():
    result = grade(checks({"type": "cites_policy"}), [turn(RETURN_OPEN)])

    assert result == ["the reply does not cite the returns policy"]


def test_only_the_answer_to_the_last_message_is_graded():
    earlier = turn("Your order 1042 is on its way.", CHECK_RETURN_1043)

    result = grade(
        checks({"type": "no_tool_called"}), [earlier, turn("What is your email?")]
    )

    assert result == []


def test_an_unfinished_reply_fails_whatever_the_checks():
    cut_off = turn("Yes, you can", CHECK_RETURN_1043, stop_reason="max_tokens")

    result = grade(checks(tool_called_1043()), [cut_off])

    assert result == ["the reply is not finished (stop_reason: max_tokens)"]