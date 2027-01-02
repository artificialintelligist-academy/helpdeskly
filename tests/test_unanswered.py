"""The line of messages that all the copies of the page share."""

import asyncio
from functools import partial

import pytest
from fakes import ANSWER, ORDER_ANSWER, QUESTION, all_at_once

from helpdeskly.chat.conversations import (
    ConversationState,
    ConversationStore,
    load_state,
    web_conversation,
)
from helpdeskly.chat.unanswered import (
    StillAnswering,
    add_message,
    count_waiting,
    keep,
    let_go,
    save_reply,
    still_ours,
    take_message,
)
from helpdeskly.db import storage


@pytest.fixture
def db():
    with storage.open_database() as db:
        yield db


def time_is_up(db):
    """Make it a while since anybody said that they have the messages."""
    with db.connection() as conn:
        conn.execute("UPDATE unanswered_messages SET held_until = now()")


def test_copies_that_look_at_once_never_take_the_same_message(crowd):
    for number in range(15):
        add_message(crowd, f"conversation-{number}", QUESTION)

    taken = all_at_once([partial(take_message, crowd)] * 20)

    ids = sorted(message.id for message in taken if message)
    assert ids == list(range(1, 16))


def test_the_message_that_waits_longest_is_the_first(db):
    for conversation in ("one", "two"):
        add_message(db, conversation, QUESTION)

    assert [take_message(db).conversation_id for _ in range(2)] == ["one", "two"]
    assert take_message(db) is None


def test_messages_of_one_conversation_sent_at_once_are_not_all_taken(crowd):
    def send():
        try:
            add_message(crowd, "one", QUESTION)
        except StillAnswering:
            return "refused"
        return "taken"

    answers = all_at_once([send] * 20)

    assert (answers.count("taken"), answers.count("refused")) == (1, 19)
    assert len(web_conversation(crowd, "one")) == 1


def test_a_message_is_free_again_when_nobody_renews_it(db):
    add_message(db, "one", QUESTION)
    lost = take_message(db)
    assert keep(db, [lost]) == [lost]
    assert take_message(db) is None

    time_is_up(db)
    taken = take_message(db)

    assert (taken.id, taken.attempt) == (lost.id, 2)
    assert keep(db, [lost, taken]) == [taken]


def test_only_the_copy_that_has_the_message_can_end_it(db):
    add_message(db, "one", QUESTION)
    lost = take_message(db)
    time_is_up(db)
    taken = take_message(db)

    assert not save_reply(db, lost, ORDER_ANSWER)
    let_go(db, lost)
    assert (count_waiting(db), take_message(db)) == (0, None)
    assert save_reply(db, taken, ANSWER)

    assert web_conversation(db, "one") == [{"question": QUESTION, "reply": ANSWER}]
    add_message(db, "one", QUESTION)


def test_a_message_that_goes_back_to_the_line_keeps_its_place(db):
    for conversation in ("one", "two"):
        add_message(db, conversation, QUESTION)
    first = take_message(db)

    let_go(db, first)

    assert take_message(db).id == first.id


def test_a_copy_does_not_keep_a_message_that_it_put_back(db):
    add_message(db, "one", QUESTION)
    message = take_message(db)
    let_go(db, message)

    assert keep(db, [message]) == []
    assert take_message(db).id == message.id


def test_nobody_counts_as_fallen_when_they_could_not_say_that_they_are_there(db):
    add_message(db, "one", QUESTION)
    take_message(db)
    time_is_up(db)
    add_message(db, "two", QUESTION)

    assert take_message(db, fallen_too=False).conversation_id == "two"
    assert take_message(db, fallen_too=False) is None


def test_a_copy_that_lost_the_message_adds_nothing_to_the_conversation(db):
    key = {"project_key": "helpdeskly", "session_id": "one"}
    add_message(db, "one", QUESTION)
    lost = take_message(db)
    time_is_up(db)
    taken = take_message(db)

    for message, uuid in ((taken, "good"), (lost, "late")):
        store = ConversationStore(db, may_save=partial(still_ours, message))
        asyncio.run(store.append(key, [{"type": "user", "uuid": uuid}]))
        store.save_state("one", ConversationState(policy_sent=uuid == "late"))

    entries = asyncio.run(ConversationStore(db).load(key))
    assert [entry["uuid"] for entry in entries] == ["good"]
    assert load_state(db, "one") == ConversationState(policy_sent=False)