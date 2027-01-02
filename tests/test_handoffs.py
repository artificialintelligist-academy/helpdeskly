"""What Helpdeskly hands off to the shop's team, from the tool to the team's list."""

import json
from functools import partial

import pytest
from fake_api import FakeError
from fakes import (
    ANSWER,
    HANDOFF_SUMMARY,
    QUESTION,
    all_at_once,
    claude_response,
    fake_client,
    find_order_call,
    hand_off_call,
    shop_call,
    ticket_response,
)

from helpdeskly.agent.tools import TOO_MANY_OPEN_HANDOFFS
from helpdeskly.cli import main
from helpdeskly.db import storage
from helpdeskly.shop.handoffs import (
    MAX_OPEN_PER_ADDRESS,
    MAX_OPEN_PER_CONVERSATION,
    TooManyOpenHandoffs,
    hand_off,
    open_handoffs,
)

MARCO = "marco.rossi@example.com"


def tool_call(call):
    return claude_response([shop_call(call)], stop_reason="tool_use")


def ask(client=None):
    return main(["ask", QUESTION], client=client or fake_client([], []))


def waiting():
    with storage.open_database() as db:
        return open_handoffs(db)


def last_tool_result(fake_api):
    [block] = [
        block
        for block in fake_api.requests[-1]["messages"][-1]["content"]
        if block["type"] == "tool_result"
    ]
    return block


def test_ask_hands_a_question_off_without_asking_anybody(fake_api):
    main(["seed"])
    fake_api.reply(
        tool_call(hand_off_call("toolu_01A", 1044)),
        claude_response([{"type": "text", "text": ANSWER}]),
    )

    exit_code = ask(fake_client([ticket_response()], []))

    assert exit_code == 0
    [handoff] = waiting()
    assert (handoff.reply_to, handoff.order_number) == (MARCO, 1044)
    assert handoff.summary == HANDOFF_SUMMARY
    assert "handed_off" in json.dumps(last_tool_result(fake_api))


def test_a_question_reaches_the_team_even_when_the_reply_fails(fake_api):
    refused = FakeError(400, "invalid_request_error", "Bad request")
    fake_api.reply(tool_call(hand_off_call("toolu_01A")), *[refused] * 4)

    exit_code = ask()

    assert exit_code == 1
    assert len(waiting()) == 1


def test_an_address_nobody_could_reply_to_is_refused(fake_api):
    fake_api.reply(
        tool_call(hand_off_call("toolu_01A", reply_to="unknown")),
        claude_response([{"type": "text", "text": "What is your email?"}]),
    )

    ask(fake_client([ticket_response()], []))

    assert last_tool_result(fake_api)["is_error"]
    assert waiting() == []


def test_a_customer_out_of_emails_can_still_be_handed_off(fake_api):
    main(["seed"])
    guesses = [
        find_order_call(f"toolu_0{number}", 1042, f"guess{number}@example.com")
        for number in range(3)
    ]
    fake_api.reply(
        *map(tool_call, guesses),
        tool_call(hand_off_call("toolu_01A", 1042, "lucia.martin@example.com")),
        claude_response([{"type": "text", "text": ANSWER}]),
    )

    ask(fake_client([ticket_response()], []))

    assert len(waiting()) == 1


def test_the_team_gets_a_question_once_with_its_last_summary():
    with storage.open_database() as db:
        for conversation, order_number, summary in [
            ("one", 1044, "Wants a refund."),
            ("one", 1044, "Wants a refund and is in a hurry."),
            ("one", None, "Asks about decaf."),
            ("one", None, "Asks about decaf in big bags."),
            ("another", 1044, "Wants a refund."),
        ]:
            hand_off(db, conversation, MARCO, order_number, summary)

    assert [handoff.summary for handoff in waiting()] == [
        "Wants a refund and is in a hurry.",
        "Asks about decaf in big bags.",
        "Wants a refund.",
    ]


@pytest.mark.parametrize(
    ("limit", "conversation", "email"),
    [
        (MAX_OPEN_PER_CONVERSATION, "one", "guess{}@example.com"),
        (MAX_OPEN_PER_ADDRESS, "conversation {}", "marco.rossi@example.com"),
    ],
    ids=["conversation", "address"],
)
def test_one_customer_cannot_fill_the_list_of_the_team(limit, conversation, email):
    with storage.open_database() as db:

        def ask_the_team(number, summary="Wants a refund."):
            hand_off(
                db, conversation.format(number), email.format(number), number, summary
            )

        for number in range(limit):
            ask_the_team(number)
        with pytest.raises(TooManyOpenHandoffs):
            ask_the_team(limit)

        ask_the_team(0, "Wants a refund and is in a hurry.")
        assert waiting()[0].summary == "Wants a refund and is in a hurry."
        main(["handoffs", "--answered", "1"])
        ask_the_team(limit)

    assert len(waiting()) == limit


def test_questions_that_arrive_at_once_do_not_get_past_the_limit(crowd):
    def ask_the_team(number):
        try:
            hand_off(crowd, f"conversation {number}", MARCO, None, "Decaf?")
        except TooManyOpenHandoffs:
            return False
        return True

    saved = all_at_once([partial(ask_the_team, number) for number in range(20)])

    assert saved.count(True) == len(waiting()) == MAX_OPEN_PER_ADDRESS


def test_an_open_question_cannot_move_to_an_address_with_too_many():
    with storage.open_database() as db:
        for number in range(MAX_OPEN_PER_ADDRESS):
            hand_off(db, f"conversation {number}", MARCO, None, "Decaf?")
        hand_off(db, "one", "lucia.martin@example.com", None, "Decaf?")

        with pytest.raises(TooManyOpenHandoffs):
            hand_off(db, "one", MARCO, None, "Big bags?")

    last = waiting()[-1]
    assert (last.reply_to, last.summary) == ("lucia.martin@example.com", "Decaf?")


def test_claude_is_told_when_a_question_does_not_reach_the_team(fake_api):
    with storage.open_database() as db:
        for number in range(MAX_OPEN_PER_ADDRESS):
            hand_off(db, f"conversation {number}", MARCO.upper(), None, "Decaf?")
    fake_api.reply(
        tool_call(hand_off_call("toolu_01A", 1044)),
        claude_response([{"type": "text", "text": ANSWER}]),
    )

    ask(fake_client([ticket_response()], []))

    result = last_tool_result(fake_api)
    assert result["is_error"]
    assert TOO_MANY_OPEN_HANDOFFS in json.dumps(result)


def test_a_question_asked_again_after_the_answer_waits_again():
    with storage.open_database() as db:
        hand_off(db, "one", MARCO, 1044, "Wants a refund.")
        main(["handoffs", "--answered", "1"])
        hand_off(db, "one", MARCO, 1044, "Did not get the refund.")

    assert [handoff.id for handoff in waiting()] == [2]


def test_handoffs_lists_them_and_whether_each_order_matches_its_email(capsys):
    main(["seed"])
    with storage.open_database() as db:
        hand_off(db, "one", "Marco.Rossi@example.com", 1044, "Wants a refund.")
        hand_off(db, "two", MARCO, 1042, "Lost the tracking number.")
        hand_off(db, "three", MARCO, None, "Asks about decaf.")
        with db.connection() as conn:
            conn.execute("UPDATE handoffs SET created_at = '2026-12-27 20:15:00'")
    capsys.readouterr()

    exit_code = main(["handoffs"])

    assert exit_code == 0
    assert capsys.readouterr().out == (
        "Waiting for the team: 3\n"
        "\n"
        "#1, 2026-12-27 20:15:00 UTC, reply to Marco.Rossi@example.com\n"
        "Order 1044, which was placed with that email\n"
        "Wants a refund.\n"
        "\n"
        "#2, 2026-12-27 20:15:00 UTC, reply to marco.rossi@example.com\n"
        "Order 1042, which was NOT placed with that email\n"
        "Lost the tracking number.\n"
        "\n"
        "#3, 2026-12-27 20:15:00 UTC, reply to marco.rossi@example.com\n"
        "Asks about decaf.\n"
    )


@pytest.mark.parametrize("handoff_id", ["1", "9"], ids=["already answered", "unknown"])
def test_only_an_open_handoff_can_be_answered(capsys, handoff_id):
    with storage.open_database() as db:
        hand_off(db, "one", MARCO, 1044, "Wants a refund.")
    assert main(["handoffs", "--answered", "1"]) == 0

    exit_code = main(["handoffs", "--answered", handoff_id])

    captured = capsys.readouterr()
    assert captured.out == "Handoff 1 is answered.\n"
    assert exit_code == 1
    assert captured.err == f"No open handoff has the id {handoff_id}.\n"