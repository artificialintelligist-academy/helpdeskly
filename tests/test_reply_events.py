"""What any copy of the page needs to show a reply that another one writes."""

import asyncio

import psycopg
import pytest
from fakes import QUESTION

from helpdeskly.chat.news import LINE, News, tell
from helpdeskly.chat.reply_events import (
    Event,
    add_events,
    ask_to_confirm,
    decide,
    end_question,
    is_decided,
    progress_of,
)
from helpdeskly.chat.unanswered import add_message, let_go, take_message
from helpdeskly.db import storage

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


def test_each_step_of_a_change_can_be_done_twice(db, message):
    # The connection can drop once it is saved, and the copy does it again.
    for _ in range(2):
        assert ask_to_confirm(db, message, "change")
    decide(db, message.id, "change", confirmed=True)

    assert [end_question(db, "change") for _ in range(2)] == [True, True]


def test_a_copy_hears_the_others_again_after_any_error(db, monkeypatch):
    connect = psycopg.connect
    away = [psycopg.errors.ReadOnlySqlTransaction("cannot execute LISTEN")]

    def connect_when_it_is_back(*args, **kwargs):
        if away:
            raise away.pop()
        return connect(*args, **kwargs)

    monkeypatch.setattr("helpdeskly.chat.news.psycopg.connect", connect_when_it_is_back)

    async def hear():
        news, loop = News(), asyncio.get_running_loop()
        listening = loop.run_in_executor(None, news.listen, loop)
        try:
            await asyncio.sleep(2)
            monkeypatch.setattr("helpdeskly.chat.news.LOOK_EVERY_SECONDS", 60)
            with news.about(LINE) as bell:
                with db.connection() as conn:
                    tell(conn, LINE)
                async with asyncio.timeout(5):
                    await bell.wait()
        finally:
            news.stop()
            await listening

    asyncio.run(hear())


def test_a_decision_that_comes_too_late_finds_nothing(db, message):
    ask_to_confirm(db, message, "change")

    assert not end_question(db, "change")

    assert not decide(db, message.id, "change", confirmed=True)