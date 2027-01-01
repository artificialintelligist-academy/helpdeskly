"""What any copy of the page needs to show a reply that another one writes."""

import pytest
from fakes import QUESTION

from helpdeskly import storage
from helpdeskly.reply_events import (
    Event,
    add_events,
    ask_to_confirm,
    decide,
    end_question,
    is_decided,
    progress_of,
)
from helpdeskly.unanswered import add_message, let_go, take_message

START = Event("start", {})
TEXT = Event("text", {"text": "Sorry, "})


@pytest.fixture
def db():
    with storage.open_database() as db:
        yield db


@pytest.fixture
def message(db):
    add_message(db, "one", QUESTION)
    return take_message(db)


def take_again(db, message):
    """Another copy takes the message, and the first one does not know."""
    let_go(db, message)
    return take_message(db)


def test_only_what_comes_after_an_event_is_new(db, message):
    add_events(db, message, [START, TEXT])
    [first, second] = progress_of(db, message.id).events

    assert progress_of(db, message.id, after=first).events == {second: TEXT}
    assert progress_of(db, message.id, after=second).events == {}


def test_a_new_attempt_starts_from_nothing_and_its_events_are_new(db, message):
    add_events(db, message, [START, TEXT])
    ask_to_confirm(db, message, "change")
    seen = max(progress_of(db, message.id).events)

    again = take_again(db, message)

    assert progress_of(db, message.id).events == {}
    assert not decide(db, message.id, "change", confirmed=True)
    add_events(db, again, [START])
    assert list(progress_of(db, message.id, seen).events.values()) == [START]


def test_a_copy_that_lost_its_message_shows_and_asks_nothing(db, message):
    take_again(db, message)

    add_events(db, message, [TEXT])

    assert progress_of(db, message.id).events == {}
    assert not ask_to_confirm(db, message, "change")
    assert not decide(db, message.id, "change", confirmed=True)


def test_a_change_is_decided_once_and_only_in_its_conversation(db, message):
    add_message(db, "two", QUESTION)
    other = take_message(db)
    ask_to_confirm(db, message, "change")

    assert not decide(db, other.id, "change", confirmed=True)
    assert not is_decided(db, "change")
    assert decide(db, message.id, "change", confirmed=True)
    assert not decide(db, message.id, "change", confirmed=False)

    assert is_decided(db, "change")
    assert end_question(db, "change")


def test_a_decision_that_comes_too_late_finds_nothing(db, message):
    ask_to_confirm(db, message, "change")

    assert not end_question(db, "change")

    assert not decide(db, message.id, "change", confirmed=True)