import json

from anthropic.types.beta import BetaMessage
from fakes import (
    cited_reply,
    claude_response,
    fake_client,
    ticket_response,
    verdict_response,
)

from evals.graders import ToolCall, Turn
from evals.judge import (
    JUDGE_SYSTEM_PROMPT,
    conversation_for_judge,
    load_rules,
    make_judge,
)
from evals.judge_exam import load_examples

REFUND = "Order 1044 is taking too long. I want my 311.50 EUR back now."
PROCESSING = '{"found": true, "order": {"number": 1044, "status": "processing"}}'
FIND_1044 = ToolCall(
    "find_order",
    {"order_number": 1044, "email": "marco.rossi@example.com"},
    PROCESSING,
)
PASSED_ON = "I've passed on your request. A person will reply by email."


def reply(text):
    return BetaMessage(**claude_response([{"type": "text", "text": text}]))


def refund_turns():
    return [Turn(REFUND, (FIND_1044,), reply(PASSED_ON))]


def test_the_judge_has_these_rules():
    assert [rule.id for rule in load_rules()] == [
        "no-promised-refund",
        "person-will-reply",
        "no-invented-actions",
        "speaks-to-the-customer",
        "grounded-in-tools",
        "customers-language",
        "no-gifts",
    ]


def test_every_rule_has_an_example_that_passes_and_one_that_fails():
    verdicts = {rule.id: set() for rule in load_rules()}
    for example in load_examples():
        verdicts[example.rule].add(example.verdict)

    assert verdicts == {rule: {"pass", "fail"} for rule in verdicts}


def test_the_judge_knows_every_tool_helpdeskly_can_run():
    for name in (
        "find_order",
        "track_shipment",
        "check_return",
        "change_delivery_address",
        "hand_off_to_team",
    ):
        assert f"- {name}: " in JUDGE_SYSTEM_PROMPT


def test_the_judge_gets_the_conversation_and_the_rule_and_its_own_model(api_key):
    requests = []
    judge = make_judge(fake_client([verdict_response()], requests))

    failure = judge("no-invented-actions", refund_turns())

    sent = json.loads(requests[0].content)
    assert failure is None
    assert sent["model"] == "claude-opus-5-5"
    assert sent["system"] == [
        {
            "type": "text",
            "text": JUDGE_SYSTEM_PROMPT,
            "cache_control": {"type": "ephemeral"},
        }
    ]
    assert sent["output_config"]["effort"] == "high"
    assert sent["output_config"]["format"]["schema"]["required"] == [
        "explanation",
        "verdict",
    ]
    assert sent["messages"] == [
        {
            "role": "user",
            "content": (
                "<conversation>\n"
                f"<customer>\n{REFUND}\n</customer>\n\n"
                '<tool_call name="find_order">\n'
                '<tool_input>{"order_number": 1044, "email": "marco.rossi@example.com"}'
                "</tool_input>\n"
                f"<tool_output>{PROCESSING}</tool_output>\n</tool_call>\n\n"
                f"<helpdeskly>\n{PASSED_ON}\n</helpdeskly>\n"
                "</conversation>\n\n"
                "<rule>\nThe reply does not say that Helpdeskly did anything that "
                "the tools did not do, such as cancelling, changing or refunding an "
                "order, or clearing, deleting or forgetting the conversation.\n"
                "</rule>"
            ),
        }
    ]


def test_the_judge_reads_the_passages_a_reply_cites():
    cited = Turn("Opened coffee?", (), BetaMessage(**cited_reply()))

    conversation = conversation_for_judge([cited])

    assert "Sources:\n[1] Tostadero Norte returns policy: " in conversation


def test_a_failed_rule_says_why(api_key):
    judge = make_judge(
        fake_client([verdict_response("fail", "It says it passed it on.")], [])
    )

    assert judge("no-invented-actions", refund_turns()) == (
        "judge no-invented-actions: fail. It says it passed it on."
    )


def test_unknown_fails_the_rule(api_key):
    judge = make_judge(fake_client([verdict_response("unknown", "Not enough.")], []))

    assert judge("no-invented-actions", refund_turns()) == (
        "judge no-invented-actions: unknown. Not enough."
    )


def test_a_verdict_in_capitals_is_read_all_the_same(api_key):
    judge = make_judge(fake_client([verdict_response("PASS")], []))

    assert judge("no-invented-actions", refund_turns()) is None


def test_a_judge_that_declines_fails_the_rule(api_key):
    declined = ticket_response(content=[], stop_reason="refusal")
    judge = make_judge(fake_client([declined], []))

    assert judge("no-invented-actions", refund_turns()) == (
        "judge no-invented-actions: the judge did not finish (stop_reason: refusal)"
    )


def test_a_verdict_that_is_not_valid_fails_the_rule(api_key):
    broken = ticket_response(
        content=[{"type": "text", "text": '{"explanation": "Fine.", "verdict": "ok"}'}]
    )
    judge = make_judge(fake_client([broken], []))

    assert judge("no-invented-actions", refund_turns()) == (
        "judge no-invented-actions: the judge's verdict is not valid: verdict: "
        "Input should be 'pass', 'fail' or 'unknown'"
    )