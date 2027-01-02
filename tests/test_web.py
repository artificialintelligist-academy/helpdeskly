"""The chat page: the real server and the real Claude Code, with a fake API."""

import asyncio
import json
import os
import signal
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager

import httpx2
import psycopg
import pytest
import uvicorn
from fake_api import FakeError
from fake_collector import FakeCollector
from fake_stripe import FakeStripe
from fakes import (
    ANSWER,
    FIRST_CONTENT,
    NEW_ADDRESS,
    ORDER_ANSWER,
    QUESTION,
    TICKET,
    change_address_call,
    cited_reply,
    claude_response,
    conversation_for_ticket,
    find_order_call,
    payments,
    refund_order_call,
    shop_call,
    without_cache_control,
)
from opentelemetry.proto.trace.v1.trace_pb2 import Status

from helpdeskly.agent.client import MAX_RETRIES, make_client
from helpdeskly.agent.conversation import COMPACTION_INSTRUCTIONS
from helpdeskly.agent.guards import too_many_emails_message
from helpdeskly.chat.unanswered import HOLD_SECONDS, MAX_ATTEMPTS, count_waiting
from helpdeskly.cli import main
from helpdeskly.db import storage
from helpdeskly.db.storage import Lock
from helpdeskly.observability.pricing import PRICES
from helpdeskly.observability.tracing import (
    ENDPOINT_VARIABLE,
    claude_code_environment,
    open_tracer,
)
from helpdeskly.shop.orders import get_order, set_payment
from helpdeskly.shop.policy import returns_policy_document
from helpdeskly.shop.seed import MARCO_ADDRESS
from helpdeskly.shop.tickets import insert_ticket
from helpdeskly.web import replies, tidy
from helpdeskly.web.app import create_app
from helpdeskly.web.metrics import open_metrics
from helpdeskly.web.replies import (
    API_RETRIES,
    MAX_MESSAGES_PER_HOUR,
    RECONNECT_MILLISECONDS,
)
from helpdeskly.web.routes import MAX_MESSAGE_CHARACTERS, RETRY_AFTER_SECONDS
from helpdeskly.web.tidy import file_tickets

FOLLOW_UP = "And when will it arrive?"
REFUND_REQUEST = "Order 1045 was cancelled. Please give me my money back."
CHANGE_REQUEST = "Please send order 1044 to Calle Mayor 5, 28013 Madrid."
# What the page gets from a database that does not answer, or that only lets read.
AWAY = [
    psycopg.OperationalError("connection refused"),
    psycopg.errors.ReadOnlySqlTransaction("read-only transaction"),
]


class ShopServer:
    """The page of the test shop, on a port that stays the same when it restarts."""

    def __init__(self) -> None:
        self.keep_serving = 0
        self.stripe = FakeStripe()
        self._thread: threading.Thread | None = None
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._listener.getsockname()[1]}"

    def start(self) -> None:
        app = create_app(
            make_client(),
            payments(self.stripe),
            stopping=lambda: self._server.should_exit,
        )
        # A page that is being followed does not hold the server back.
        self._server = uvicorn.Server(
            uvicorn.Config(
                app,
                log_level="warning",
                timeout_lame_duck=self.keep_serving,
                timeout_graceful_shutdown=1,
            )
        )
        self._thread = threading.Thread(
            target=self._server.run, kwargs={"sockets": [self._listener.dup()]}
        )
        self._thread.start()
        while not self._server.started and self._thread.is_alive():
            time.sleep(0.01)

    def stop(self) -> None:
        if self._thread is not None:
            self._server.should_exit = True
            self._thread.join()

    def close(self) -> None:
        self._listener.close()


@pytest.fixture
def shop(fake_api, monkeypatch):
    """Serve the page of the test shop on a free port of this computer.

    It gives up on a failing API as soon as the terminal does, to be quick.
    """
    monkeypatch.setattr("helpdeskly.web.replies.API_RETRIES", MAX_RETRIES)
    monkeypatch.setattr("helpdeskly.web.replies.FINISH_SECONDS", 1)
    main(["seed"])
    server = ShopServer()
    server.start()
    yield server
    fake_api.ready.set()
    fake_api.go_on.set()
    server.stop()
    server.close()


@pytest.fixture
def other_shop(shop):
    """Another copy of the page, with the same database, that the test starts."""
    server = ShopServer()
    yield server
    server.stop()
    server.close()


@pytest.fixture
def shop_url(shop):
    return shop.url


@pytest.fixture
def browser(shop_url):
    """A customer's browser, which keeps the cookie the page gives it."""
    with httpx2.Client(base_url=shop_url, timeout=30) as client:
        yield client


def reply(text, usage=None):
    message = claude_response([{"type": "text", "text": text}])
    return {**message, "usage": usage} if usage else message


def tool_call(call):
    return claude_response([shop_call(call)], stop_reason="tool_use")


def send(browser, text=QUESTION):
    response = browser.post("/api/messages", json={"text": text})
    assert response.status_code == 202, response.text


def conversation(browser):
    return browser.get("/api/conversation").json()


def answered(browser):
    """Wait until Claude is not answering, and return what the page shows."""
    deadline = time.monotonic() + 30
    while (now := conversation(browser))["answering"]:
        assert time.monotonic() < deadline, "Claude is still answering"
        time.sleep(0.02)
    return [(message["question"], message["reply"]) for message in now["messages"]]


def chat(browser, *texts):
    """Send each message once the one before is answered."""
    for text in texts:
        send(browser, text)
        messages = answered(browser)
    return messages


def follow(browser, after=None):
    """Follow the reply being written: each event comes as soon as it happens.

    With after, as a browser that connects again and says the last event it got.
    """
    headers = {} if after is None else {"Last-Event-ID": after}
    request = browser.build_request("GET", "/api/reply", headers=headers)
    response = browser.send(request, stream=True)
    assert response.status_code == 200
    return events_of(response)


def events_of(response):
    for name, data, _ in events_with_ids(response):
        yield name, data


def events_with_ids(response):
    with closing(response):
        event = {}
        for line in response.iter_lines():
            name, _, value = line.partition(": ")
            if line:
                event[name] = value
                continue
            if "event" in event:
                yield event["event"], json.loads(event["data"]), event.get("id")
            event = {}


def test_the_page_can_only_use_what_the_shop_serves(browser):
    page = browser.get("/")

    assert page.status_code == 200
    assert "Tostadero Norte" in page.text
    assert f'maxlength="{MAX_MESSAGE_CHARACTERS}"' in page.text
    assert page.headers["content-security-policy"] == (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'"
    )


def test_a_customer_gets_the_reply_even_when_nobody_waited_for_it(fake_api, browser):
    fake_api.reply(cited_reply())

    [(question, answer)] = chat(browser, QUESTION)

    assert question == QUESTION
    assert answer.startswith("Sorry, opened coffee cannot be returned[1][2].")
    assert "Sources:\n[1] Tostadero Norte returns policy:" in answer


def spoken(request):
    """The messages of a request, without the ones Claude Code adds of its own."""
    return [
        without_cache_control(message["content"])
        for message in request["messages"]
        if message["role"] != "system"
    ]


def test_each_message_goes_on_with_the_same_conversation(fake_api, browser):
    fake_api.reply(reply(ANSWER), reply(ORDER_ANSWER))

    messages = chat(browser, QUESTION, FOLLOW_UP)

    assert messages == [(QUESTION, ANSWER), (FOLLOW_UP, ORDER_ANSWER)]
    assert spoken(fake_api.requests[1]) == [
        FIRST_CONTENT,
        [{"type": "text", "text": ANSWER}],
        [{"type": "text", "text": FOLLOW_UP}],
    ]


def test_only_the_cookie_opens_the_conversation(fake_api, browser, shop_url):
    fake_api.reply(reply(ANSWER), reply(ORDER_ANSWER))
    response = browser.post("/api/messages", json={"text": QUESTION})
    answered(browser)
    invented = "4b1e9a62-1c1f-4c8e-9d1a-6f0c2a7e5b30"

    with httpx2.Client(
        base_url=shop_url, cookies={"helpdeskly_conversation": invented}
    ) as stranger:
        assert conversation(stranger) == {"messages": [], "answering": False}
        given = stranger.post("/api/messages", json={"text": FOLLOW_UP})

    [cookie] = response.headers.get_list("set-cookie")
    name, *attributes = cookie.split("; ")
    assert sorted(attributes) == [
        "HttpOnly",
        "Max-Age=2592000",
        "Path=/",
        "SameSite=strict",
    ]
    assert invented not in given.headers["set-cookie"]
    assert name not in given.headers["set-cookie"]


def conversation_ids():
    """The ids of the conversations of the page, as the shop's team sees them."""
    with storage.open_database() as db, db.connection() as conn:
        rows = conn.execute("SELECT DISTINCT session_id FROM web_messages")
        return [row["session_id"] for row in rows]


def test_the_id_of_a_conversation_does_not_open_it(fake_api, browser, shop_url):
    fake_api.reply(reply(ANSWER))
    chat(browser, QUESTION)
    [conversation_id] = conversation_ids()

    with httpx2.Client(
        base_url=shop_url, cookies={"helpdeskly_conversation": conversation_id}
    ) as stranger:
        assert conversation(stranger) == {"messages": [], "answering": False}


def test_the_reply_comes_while_claude_writes_it(fake_api, browser):
    fake_api.go_on.clear()
    fake_api.reply(tool_call(find_order_call("toolu_01A", 1042)), reply(ORDER_ANSWER))
    send(browser)
    events = follow(browser)

    assert [next(events) for _ in range(4)] == [
        ("start", {}),
        ("tool", {}),
        ("start", {}),
        ("text", {"text": ORDER_ANSWER}),
    ]
    fake_api.go_on.set()
    assert list(events) == [("end", {})]


def test_a_page_opened_halfway_gets_the_reply_from_its_first_event(fake_api, browser):
    fake_api.reply(tool_call(change_address_call("toolu_01A")), reply(ORDER_ANSWER))
    send(browser)
    events = follow(browser)
    seen = [next(events) for _ in range(3)]

    again = follow(browser)

    assert [name for name, _ in seen] == ["start", "tool", "confirm"]
    assert [next(again) for _ in range(3)] == seen


@pytest.mark.parametrize(
    ("confirmed", "address"), [(True, NEW_ADDRESS), (False, MARCO_ADDRESS)]
)
def test_the_customer_confirms_a_change_in_the_page(
    fake_api, browser, confirmed, address
):
    fake_api.go_on.clear()
    fake_api.reply(tool_call(change_address_call("toolu_01A")), reply("Noted."))
    send(browser, CHANGE_REQUEST)
    events = follow(browser)
    change = next(data for name, data in events if name == "confirm")

    decision = {"id": change.pop("id"), "confirmed": confirmed}
    assert browser.post("/api/decisions", json=decision).status_code == 204

    assert change == {
        "order_number": 1044,
        "old_address": MARCO_ADDRESS,
        "new_address": NEW_ADDRESS,
    }
    assert ("decided", {"id": decision["id"]}) in events
    fake_api.go_on.set()
    assert answered(browser) == [(CHANGE_REQUEST, "Noted.")]
    with storage.open_database() as db, db.connection() as conn:
        assert get_order(conn, 1044).delivery_address == address


def test_a_change_nobody_confirms_is_not_made(fake_api, browser, monkeypatch):
    monkeypatch.setattr("helpdeskly.web.replies.CONFIRM_SECONDS", 0.1)
    fake_api.reply(tool_call(change_address_call("toolu_01A")), reply("Not changed."))

    assert chat(browser, CHANGE_REQUEST) == [(CHANGE_REQUEST, "Not changed.")]
    with storage.open_database() as db, db.connection() as conn:
        assert get_order(conn, 1044).delivery_address == MARCO_ADDRESS


def test_a_decision_nobody_waits_for_is_refused(fake_api, browser):
    fake_api.ready.clear()
    fake_api.reply(reply(ANSWER))
    send(browser)

    response = browser.post("/api/decisions", json={"id": "made-up", "confirmed": True})

    assert response.status_code == 404


def test_a_conversation_gets_one_reply_at_a_time_also_past_the_limits(
    fake_api, browser, monkeypatch
):
    monkeypatch.setattr("helpdeskly.web.replies.MAX_WAITING", 1)
    monkeypatch.setattr("helpdeskly.web.replies.MAX_MESSAGES_PER_HOUR", 1)
    fake_api.ready.clear()
    fake_api.reply(reply(ANSWER))
    send(browser)
    monkeypatch.setattr("helpdeskly.web.replies.MAX_WAITING", 0)

    response = browser.post("/api/messages", json={"text": FOLLOW_UP})
    fake_api.ready.set()

    assert response.status_code == 409
    assert answered(browser) == [(QUESTION, ANSWER)]


@pytest.mark.parametrize("text", ["", " \n", "x" * 4001, "Hi\0"])
def test_a_message_must_say_something_and_not_too_much(browser, text):
    response = browser.post("/api/messages", json={"text": text})

    assert response.status_code == 422
    assert conversation(browser) == {"messages": [], "answering": False}


@pytest.mark.parametrize(
    ("failures", "why"),
    [
        (
            [FakeError(401, "authentication_error", "invalid x-api-key")] * 3,
            "The API key was rejected. Check ANTHROPIC_API_KEY in .env.",
        ),
        (
            [claude_response([], stop_reason="refusal")] * 2,
            "Claude declined to answer this message.",
        ),
    ],
)
def test_only_the_log_says_why_there_is_no_reply(
    fake_api, browser, caplog, failures, why
):
    fake_api.reply(*failures)

    assert chat(browser, QUESTION) == [(QUESTION, None)]
    assert why in caplog.messages

    fake_api.reply(reply(ANSWER))
    assert chat(browser, QUESTION) == [(QUESTION, None), (QUESTION, ANSWER)]


def test_a_customer_can_start_another_conversation(fake_api, browser):
    fake_api.reply(reply(ANSWER))
    chat(browser, QUESTION)

    assert browser.delete("/api/conversation").status_code == 204

    assert conversation(browser) == {"messages": [], "answering": False}


@pytest.fixture
def busy_shop(monkeypatch):
    """Make the page file tickets and forget all the time. It goes before browser."""
    monkeypatch.setattr("helpdeskly.web.tidy.TIDY_EVERY_SECONDS", 0.05)


def test_old_conversations_are_forgotten_while_the_page_runs(
    busy_shop, fake_api, browser
):
    fake_api.reply(reply(ANSWER))
    chat(browser, QUESTION)

    with storage.open_database() as db, db.connection() as conn:
        for table in ("conversation_entries", "web_messages"):
            conn.execute(f"UPDATE {table} SET stored_at = now() - interval '31 days'")

    deadline = time.monotonic() + 10
    while conversation(browser)["messages"]:
        assert time.monotonic() < deadline, "The conversation is still there"
        time.sleep(0.02)


def test_old_conversations_are_forgotten_when_the_tickets_fail(
    busy_shop, fake_api, browser, monkeypatch
):
    async def broken(*args):
        raise RuntimeError("no tickets today")

    monkeypatch.setattr(tidy, "file_tickets", broken)
    fake_api.reply(reply(ANSWER))
    chat(browser, QUESTION)
    with storage.open_database() as db, db.connection() as conn:
        for table in ("conversation_entries", "web_messages"):
            conn.execute(f"UPDATE {table} SET stored_at = now() - interval '31 days'")

    deadline = time.monotonic() + 10
    while conversation(browser)["messages"]:
        assert time.monotonic() < deadline, "The conversation is still there"
        time.sleep(0.02)


def written_ticket(ticket=TICKET):
    return reply(json.dumps(ticket))


def stop_writing():
    """Make it an hour and a minute since the customers wrote their last message."""
    with storage.open_database() as db, db.connection() as conn:
        conn.execute(
            "UPDATE web_messages SET stored_at = now() - interval '61 minutes'"
        )


def tickets(count):
    """Wait until there are this many tickets, and return what each one covers."""
    deadline = time.monotonic() + 10
    with storage.open_database() as db:
        while True:
            with db.connection() as conn:
                rows = conn.execute("SELECT question, reply FROM tickets").fetchall()
            if len(rows) >= count:
                return [tuple(row.values()) for row in rows]
            assert time.monotonic() < deadline, "The ticket was not filed"
            time.sleep(0.02)


def test_a_conversation_gets_its_ticket_once_the_customer_stops_writing(
    busy_shop, fake_api, browser, ticket_key
):
    fake_api.reply(reply(ANSWER), reply(ORDER_ANSWER), written_ticket())
    chat(browser, QUESTION, FOLLOW_UP)
    time.sleep(0.2)
    assert len(fake_api.requests) == 2

    stop_writing()

    assert tickets(1) == [(f"{QUESTION}\n\n{FOLLOW_UP}", f"{ANSWER}\n\n{ORDER_ANSWER}")]
    [message] = fake_api.requests[2]["messages"]
    assert message["content"] == conversation_for_ticket(
        ticket_key, (QUESTION, ANSWER), (FOLLOW_UP, ORDER_ANSWER)
    )


def test_a_customer_who_comes_back_gets_a_ticket_for_the_new_messages(
    busy_shop, fake_api, browser
):
    fake_api.reply(reply(ANSWER), written_ticket())
    chat(browser, QUESTION)
    stop_writing()
    tickets(1)

    fake_api.reply(reply(ORDER_ANSWER), written_ticket())
    chat(browser, FOLLOW_UP)
    stop_writing()

    assert tickets(2) == [(QUESTION, ANSWER), (FOLLOW_UP, ORDER_ANSWER)]


def test_two_copies_do_not_file_tickets_at_the_same_time(
    busy_shop, fake_api, browser, ticket_key
):
    fake_api.reply(reply(ANSWER), written_ticket())
    with psycopg.connect(storage.database_url()) as other_copy:
        other_copy.execute("SELECT pg_advisory_lock(%s)", (Lock.TIDY,))
        chat(browser, QUESTION)
        stop_writing()
        time.sleep(0.5)
        assert tickets(0) == []

    assert tickets(1) == [(QUESTION, ANSWER)]


def test_a_ticket_the_api_did_not_write_is_tried_again(
    busy_shop, fake_api, browser, caplog
):
    refused = FakeError(400, "invalid_request_error", "Bad request")
    fake_api.reply(reply(ANSWER), refused, written_ticket())
    chat(browser, QUESTION)

    stop_writing()

    assert tickets(1) == [(QUESTION, ANSWER)]
    assert any("it will be tried again" in message for message in caplog.messages)


TOO_BIG_TO_SAVE = {**TICKET, "order_numbers": [123456789012345678901]}


@pytest.mark.parametrize(
    ("answer", "requests"),
    [
        (FakeError(400, "invalid_request_error", "Bad request"), 3),
        (written_ticket(TOO_BIG_TO_SAVE), 2),
    ],
    ids=["refused, so tried again", "cannot be saved, so paid for once"],
)
def test_a_conversation_without_a_ticket_does_not_stop_the_others(
    fake_api, answer, requests
):
    with storage.open_database() as db:
        with db.connection() as conn:
            conn.cursor().executemany(
                "INSERT INTO web_messages (session_id, question, reply, stored_at) "
                "VALUES (%s, %s, %s, now() - interval '61 minutes')",
                [("one", QUESTION, ANSWER), ("two", FOLLOW_UP, ORDER_ANSWER)],
            )
        fake_api.reply(answer, written_ticket(), answer)

        with open_metrics(db) as metrics:
            for _ in range(2):
                asyncio.run(file_tickets(db, make_client(), metrics))

    assert tickets(1) == [(FOLLOW_UP, ORDER_ANSWER)]
    assert len(fake_api.requests) == requests


def test_a_conversation_claude_writes_no_ticket_for_is_paid_for_once(
    busy_shop, fake_api, browser, caplog
):
    fake_api.reply(reply(ANSWER), written_ticket({**TICKET, "language": "English"}))
    chat(browser, QUESTION)

    stop_writing()
    deadline = time.monotonic() + 10
    while not any("No ticket filed." in message for message in caplog.messages):
        assert time.monotonic() < deadline
        time.sleep(0.02)
    time.sleep(0.2)

    assert len(fake_api.requests) == 2
    assert tickets(0) == []


def test_a_ticket_the_database_could_not_take_is_filed_next_time(
    busy_shop, fake_api, browser, monkeypatch
):
    insert = insert_ticket
    away = [psycopg.OperationalError("connection refused")]

    def insert_when_it_is_back(*args):
        if away:
            raise away.pop()
        return insert(*args)

    monkeypatch.setattr(tidy, "insert_ticket", insert_when_it_is_back)
    fake_api.reply(reply(ANSWER), written_ticket(), written_ticket())
    chat(browser, QUESTION)

    stop_writing()

    assert tickets(1) == [(QUESTION, ANSWER)]


def test_messages_without_a_reply_get_no_ticket(busy_shop, fake_api, browser):
    fake_api.reply(*[FakeError(401, "authentication_error", "invalid x-api-key")] * 3)
    chat(browser, QUESTION)
    asked = len(fake_api.requests)

    stop_writing()
    time.sleep(0.2)

    assert len(fake_api.requests) == asked
    assert tickets(0) == []


@pytest.mark.parametrize(
    ("save", "answer", "shown"),
    [
        ("save_reply", reply(ANSWER), ANSWER),
        ("give_up", FakeError(400, "invalid_request_error", "Bad request"), None),
    ],
)
def test_no_message_waits_for_ever_when_the_database_is_away_for_a_moment(
    fake_api, browser, monkeypatch, save, answer, shown
):
    saved = getattr(replies, save)
    away = list(AWAY)

    def save_when_it_is_back(*args):
        if away:
            raise away.pop()
        return saved(*args)

    monkeypatch.setattr(replies, "TRY_AGAIN_SECONDS", 0.01)
    monkeypatch.setattr(replies, save, save_when_it_is_back)
    fake_api.reply(answer)

    assert chat(browser, QUESTION) == [(QUESTION, shown)]
    with storage.open_database() as db:
        assert count_waiting(db) == 0


@pytest.mark.parametrize(
    ("step", "problem"),
    [
        ("replies.take_message", psycopg.OperationalError("connection refused")),
        ("replies.take_message", RuntimeError("can't start new thread")),
        ("store.save_state", psycopg.OperationalError("connection refused")),
    ],
)
def test_a_message_waits_while_the_server_cannot_answer_it(
    fake_api, browser, monkeypatch, step, problem
):
    module, name = step.split(".")
    module = {"replies": replies, "store": replies.ConversationStore}[module]
    working = getattr(module, name)
    away = [problem]

    def work_when_it_is_back(*args):
        if away:
            raise away.pop()
        return working(*args)

    monkeypatch.setattr(replies, "TRY_AGAIN_SECONDS", 0.01)
    monkeypatch.setattr(module, name, work_when_it_is_back)
    fake_api.reply(*[reply(ANSWER)] * 2)

    assert chat(browser, QUESTION) == [(QUESTION, ANSWER)]
    # Claude reads the question once, with nothing of the reply that was lost.
    assert spoken(fake_api.requests[-1]) == [FIRST_CONTENT]


def test_a_message_waits_when_its_conversation_cannot_be_read(
    fake_api, browser, monkeypatch
):
    fake_api.reply(reply(ANSWER), reply(ORDER_ANSWER))
    chat(browser, QUESTION)
    load = replies.ConversationStore.load
    away = [psycopg.OperationalError("connection refused")]

    async def load_when_it_is_back(*args):
        if away:
            raise away.pop()
        return await load(*args)

    monkeypatch.setattr(replies, "TRY_AGAIN_SECONDS", 0.01)
    monkeypatch.setattr(replies.ConversationStore, "load", load_when_it_is_back)

    assert chat(browser, FOLLOW_UP)[-1] == (FOLLOW_UP, ORDER_ANSWER)


def test_the_page_goes_on_while_the_messages_wait_for_the_database(
    fake_api, customers, monkeypatch
):
    away = [psycopg.OperationalError("connection refused")] * 3
    save, asked, back = replies.save_reply, threading.Event(), threading.Event()
    asking = []

    def save_when_it_is_back(*args):
        if away:
            raise away.pop()
        return save(*args)

    def slow_answer(db):
        asking.append(1)
        asked.set()
        return back.wait(timeout=10)

    monkeypatch.setattr(replies, "TRY_AGAIN_SECONDS", 0.01)
    monkeypatch.setattr(replies, "save_reply", save_when_it_is_back)
    monkeypatch.setattr(replies, "database_answers", slow_answer)
    fake_api.reply(*[reply(ANSWER)] * 3)
    for customer in customers:
        send(customer)
    assert asked.wait(timeout=10)
    time.sleep(0.2)

    assert customers[0].get("/", timeout=2).status_code == 200
    assert len(asking) == 1

    back.set()
    for customer in customers:
        assert answered(customer) == [(QUESTION, ANSWER)]


def wait_for_requests(fake_api, count):
    deadline = time.monotonic() + 30
    while len(fake_api.requests) < count:
        assert time.monotonic() < deadline, "Claude was not asked"
        time.sleep(0.02)


def test_a_refund_whose_reply_was_cut_by_a_restart_is_answered_and_made_once(
    fake_api, shop, browser
):
    with storage.open_database() as db, db.connection() as conn:
        total = get_order(conn, 1045).total_cents
        set_payment(db, 1045, shop.stripe.add_payment(total))
    fake_api.reply(reply(ANSWER))
    chat(browser, QUESTION)
    fake_api.reply(
        tool_call(refund_order_call("toolu_01A", 1045)),
        FakeError(529, "overloaded_error", "Overloaded"),
    )
    # The answer to the second request, after the refund, never comes in time.
    fake_api.hold_from = 3
    send(browser, REFUND_REQUEST)
    wait_for_requests(fake_api, 3)
    [charge] = shop.stripe.charges.values()
    assert charge["amount_refunded"] == total

    shop.stop()
    fake_api.hold_from = None
    fake_api.ready.set()
    fake_api.responses.clear()
    fake_api.reply(
        tool_call(refund_order_call("toolu_01B", 1045)), reply("It is refunded.")
    )
    shop.start()

    assert answered(browser) == [
        (QUESTION, ANSWER),
        (REFUND_REQUEST, "It is refunded."),
    ]
    assert charge["amount_refunded"] == total
    # Claude reads the question once, with nothing of the reply that was cut.
    assert spoken(fake_api.requests[3]) == [
        FIRST_CONTENT,
        [{"type": "text", "text": ANSWER}],
        [returns_policy_document(), {"type": "text", "text": REFUND_REQUEST}],
    ]


@contextmanager
def through(server, browser):
    """The same customer, whose requests now reach another copy of the page."""
    with httpx2.Client(
        base_url=server.url, cookies=browser.cookies, timeout=30
    ) as other:
        yield other


@pytest.fixture
def short_hold(monkeypatch):
    """Make a message free soon when nobody renews it. It goes before browser."""
    monkeypatch.setattr("helpdeskly.chat.unanswered.HOLD_SECONDS", 2)
    monkeypatch.setattr("helpdeskly.web.replies.HOLD_SECONDS", 2)
    monkeypatch.setattr("helpdeskly.web.replies.KEEP_EVERY_SECONDS", 0.2)


def test_a_copy_that_starts_leaves_the_others_their_messages(
    short_hold, fake_api, browser, other_shop
):
    fake_api.ready.clear()
    fake_api.reply(reply(ANSWER))
    send(browser)
    wait_for_requests(fake_api, 1)

    other_shop.start()
    # Long enough for the message to be free, if nobody renewed it.
    time.sleep(3)
    fake_api.ready.set()

    assert answered(browser) == [(QUESTION, ANSWER)]
    assert len(fake_api.requests) == 1


def test_any_copy_shows_the_reply_and_takes_the_decision(
    fake_api, browser, other_shop
):
    fake_api.go_on.clear()
    fake_api.reply(tool_call(change_address_call("toolu_01A")), reply("Noted."))
    send(browser, CHANGE_REQUEST)
    wait_for_requests(fake_api, 1)
    other_shop.start()

    with through(other_shop, browser) as other:
        events = follow(other)
        change = next(data for name, data in events if name == "confirm")
        decision = {"id": change["id"], "confirmed": True}
        assert other.post("/api/decisions", json=decision).status_code == 204
        # The page that is open in the first copy may have it too.
        assert browser.post("/api/decisions", json=decision).status_code == 404

        assert ("text", {"text": "Noted."}) in events
        fake_api.go_on.set()
        assert list(events) == [("end", {})]
        assert answered(other) == [(CHANGE_REQUEST, "Noted.")]
    with storage.open_database() as db, db.connection() as conn:
        assert get_order(conn, 1044).delivery_address == NEW_ADDRESS


def test_a_browser_that_connects_again_gets_only_what_it_missed(
    fake_api, browser, other_shop
):
    fake_api.go_on.clear()
    fake_api.reply(tool_call(find_order_call("toolu_01A", 1042)), reply(ORDER_ANSWER))
    send(browser)
    request = browser.build_request("GET", "/api/reply")
    events = events_with_ids(browser.send(request, stream=True))
    seen = [next(events) for _ in range(3)]
    events.close()
    other_shop.start()

    with through(other_shop, browser) as other:
        again = follow(other, after=seen[-1][2])
        fake_api.go_on.set()

        assert [name for name, _, _ in seen] == ["start", "tool", "start"]
        assert next(again) == ("text", {"text": ORDER_ANSWER})


def test_a_reply_comes_at_once_because_the_copies_tell_each_other(
    fake_api, browser, other_shop, monkeypatch
):
    monkeypatch.setattr("helpdeskly.chat.news.LOOK_EVERY_SECONDS", 60)
    # The looks that began before the change last a second at most.
    time.sleep(1)
    other_shop.start()
    fake_api.reply(tool_call(change_address_call("toolu_01A")), reply("Noted."))
    started = time.monotonic()

    with through(other_shop, browser) as other:
        send(browser, CHANGE_REQUEST)
        change = next(data for name, data in follow(browser) if name == "confirm")
        other.cookies = browser.cookies
        other.post("/api/decisions", json={"id": change["id"], "confirmed": True})
        assert answered(other) == [(CHANGE_REQUEST, "Noted.")]

    assert time.monotonic() - started < 30


def test_the_news_that_get_lost_only_make_the_customer_wait_a_little(
    fake_api, monkeypatch, request
):
    monkeypatch.setattr("helpdeskly.chat.news.News.listen", lambda news, loop: None)
    browser = request.getfixturevalue("browser")
    fake_api.go_on.clear()
    fake_api.reply(tool_call(change_address_call("toolu_01A")), reply("Noted."))

    send(browser, CHANGE_REQUEST)
    events = follow(browser)
    change = next(data for name, data in events if name == "confirm")
    browser.post("/api/decisions", json={"id": change["id"], "confirmed": True})

    assert ("text", {"text": "Noted."}) in events


@pytest.mark.parametrize("problem", AWAY, ids=["away", "read-only"])
@pytest.mark.parametrize("step", ["ask_to_confirm", "is_decided", "end_question"])
def test_a_change_is_made_although_the_database_was_away_for_a_moment(
    fake_api, browser, monkeypatch, step, problem
):
    work, away = getattr(replies, step), [problem]

    def work_when_it_is_back(*args):
        if away:
            raise away.pop()
        return work(*args)

    monkeypatch.setattr(replies, step, work_when_it_is_back)
    fake_api.reply(tool_call(change_address_call("toolu_01A")), reply("Noted."))
    send(browser, CHANGE_REQUEST)
    change = next(data for name, data in follow(browser) if name == "confirm")
    browser.post("/api/decisions", json={"id": change["id"], "confirmed": True})

    assert answered(browser) == [(CHANGE_REQUEST, "Noted.")]
    assert away == []
    with storage.open_database() as db, db.connection() as conn:
        assert get_order(conn, 1044).delivery_address == NEW_ADDRESS


@pytest.mark.parametrize("problem", AWAY, ids=["away", "read-only"])
def test_what_the_customer_sees_waits_for_the_database_too(
    fake_api, browser, monkeypatch, problem
):
    save, away = replies.add_events, [problem]

    def save_when_it_is_back(*args):
        if away:
            raise away.pop()
        return save(*args)

    monkeypatch.setattr(replies, "add_events", save_when_it_is_back)
    fake_api.go_on.clear()
    fake_api.reply(reply(ANSWER))
    send(browser)
    events = follow(browser)

    assert [next(events) for _ in range(2)] == [
        ("start", {}),
        ("text", {"text": ANSWER}),
    ]


def test_a_copy_that_is_stopping_serves_but_takes_no_messages(
    fake_api, shop, browser, other_shop
):
    shop.stop()
    shop.keep_serving = 3
    shop.start()
    fake_api.reply(reply(ANSWER))
    stopping = threading.Thread(target=shop.stop)
    stopping.start()
    time.sleep(0.5)

    send(browser)
    # As soon as it would have taken the message, and more.
    time.sleep(1.5)
    assert conversation(browser)["answering"]
    assert fake_api.requests == []

    other_shop.start()
    stopping.join()
    with through(other_shop, browser) as other:
        assert answered(other) == [(QUESTION, ANSWER)]


@pytest.mark.parametrize("problem", AWAY, ids=["away", "read-only"])
def test_a_copy_stops_well_when_the_database_is_away(
    fake_api, traces, shop, browser, monkeypatch, caplog, problem
):
    def away(*args):
        raise problem

    monkeypatch.setattr(replies, "let_go", away)
    fake_api.hold_from = 1
    fake_api.reply(reply("Never read."))
    send(browser)
    wait_for_requests(fake_api, 1)

    shop.stop()

    assert any("were not put back" in message for message in caplog.messages)
    # What comes after in the stop is done too: the last traces leave.
    assert "reply" in [span.name for span in traces.spans]


def test_the_browser_is_told_when_to_connect_again(fake_api, browser):
    fake_api.ready.clear()
    fake_api.reply(reply(ANSWER))
    send(browser)

    with browser.stream("GET", "/api/reply") as response:
        assert next(response.iter_lines()) == f"retry: {RECONNECT_MILLISECONDS}"


def test_a_copy_that_stops_ends_the_reply_it_is_writing(
    fake_api, shop, browser, other_shop, monkeypatch
):
    monkeypatch.setattr("helpdeskly.web.replies.FINISH_SECONDS", 20)
    fake_api.ready.clear()
    fake_api.reply(reply(ANSWER))
    send(browser)
    wait_for_requests(fake_api, 1)
    other_shop.start()

    threading.Timer(1, fake_api.ready.set).start()
    shop.stop()

    with through(other_shop, browser) as other:
        assert answered(other) == [(QUESTION, ANSWER)]
    assert len(fake_api.requests) == 1


def test_another_copy_answers_at_once_what_one_leaves_halfway(
    fake_api, shop, browser, other_shop
):
    fake_api.hold_from = 1
    fake_api.reply(reply("Never read."))
    send(browser)
    wait_for_requests(fake_api, 1)
    fake_api.hold_from = None
    fake_api.reply(reply(ANSWER))
    other_shop.start()

    shop.stop()
    stopped = time.monotonic()
    wait_for_requests(fake_api, 2)
    fake_api.ready.set()

    assert time.monotonic() - stopped < HOLD_SECONDS / 2
    with through(other_shop, browser) as other:
        assert answered(other) == [(QUESTION, ANSWER)]


def test_a_copy_stops_writing_when_another_one_took_its_message(
    one_place, short_hold, fake_api, browser
):
    fake_api.hold_from = 1
    fake_api.reply(reply("Never read."), reply(ANSWER))
    send(browser)
    wait_for_requests(fake_api, 1)

    # What the database looks like when another copy took it, and then let it go.
    with storage.open_database() as db, db.connection() as conn:
        conn.execute(
            "UPDATE unanswered_messages SET attempts = attempts + 1, held_until = NULL"
        )

    # There is one place, so it was free again before the API answered.
    wait_for_requests(fake_api, 2)
    fake_api.hold_from = None
    fake_api.ready.set()
    assert answered(browser) == [(QUESTION, ANSWER)]


def test_a_copy_that_starts_waits_to_know_who_has_fallen(
    short_hold, fake_api, shop, browser
):
    fake_api.hold_from = 1
    fake_api.reply(reply("Never read."))
    send(browser)
    wait_for_requests(fake_api, 1)
    shop.stop()
    # As when the database comes back, and another copy could not renew it.
    with storage.open_database() as db, db.connection() as conn:
        conn.execute("UPDATE unanswered_messages SET held_until = now()")
    fake_api.hold_from = None
    fake_api.ready.set()
    fake_api.responses.clear()
    fake_api.reply(reply(ANSWER))

    shop.start()
    time.sleep(1)

    assert len(fake_api.requests) == 1
    assert answered(browser) == [(QUESTION, ANSWER)]


def test_a_customer_leaves_the_line_when_another_copy_takes_the_message(
    one_place, fake_api, customers
):
    fake_api.ready.clear()
    fake_api.reply(reply(ANSWER))
    first, second, _ = customers
    send(first)
    wait_for_requests(fake_api, 1)
    send(second)
    events = follow(second)
    assert next(events) == ("waiting", {"ahead": 0})

    # What the database looks like when another copy took it.
    with storage.open_database() as db, db.connection() as conn:
        conn.execute(
            "UPDATE unanswered_messages SET attempts = attempts + 1, "
            "held_until = now() + interval '1 minute' WHERE held_until IS NULL"
        )

    assert next(events) == ("start", {})


def test_a_reply_that_is_stopped_halfway_is_counted_at_its_cost(
    short_hold, fake_api, shop, browser
):
    fake_api.hold_from = 2
    fake_api.reply(tool_call(find_order_call("toolu_01A", 1042)), reply("Never read."))
    send(browser)
    wait_for_requests(fake_api, 2)

    shop.stop()

    assert [row[0] for row in measures()] == [640]


def test_a_copy_that_takes_its_own_message_again_answers_it_once(
    short_hold, fake_api, browser, monkeypatch
):
    # The message is not renewed, and nobody notices.
    monkeypatch.setattr("helpdeskly.web.replies.keep", lambda db, messages: list(messages))
    fake_api.hold_from = 1
    fake_api.reply(reply("Never saved."), reply(ANSWER), reply(ORDER_ANSWER))
    send(browser)
    wait_for_requests(fake_api, 2)
    fake_api.hold_from = None
    fake_api.ready.set()

    assert answered(browser) == [(QUESTION, ANSWER)]
    assert chat(browser, FOLLOW_UP)[-1] == (FOLLOW_UP, ORDER_ANSWER)


def test_a_reply_that_ends_while_the_database_is_away_is_not_written_again(
    short_hold, fake_api, browser, monkeypatch
):
    # The line is the first that sees the database again.
    line_is_back, back = threading.Event(), threading.Event()

    def when(back, work):
        def tried(*args, **kwargs):
            if not back.is_set():
                raise psycopg.OperationalError("connection refused")
            return work(*args, **kwargs)

        return tried

    monkeypatch.setattr(replies, "TRY_AGAIN_SECONDS", 0.5)
    fake_api.ready.clear()
    fake_api.reply(*[reply(ANSWER)] * 2)
    send(browser)
    wait_for_requests(fake_api, 1)
    monkeypatch.setattr(replies, "database_answers", lambda db: back.is_set())
    monkeypatch.setattr(replies, "take_message", when(line_is_back, replies.take_message))
    for step in ("keep", "save_reply"):
        monkeypatch.setattr(replies, step, when(back, getattr(replies, step)))
    fake_api.ready.set()
    # Longer than the time of the message.
    time.sleep(3)
    line_is_back.set()
    time.sleep(1.5)
    back.set()

    assert answered(browser) == [(QUESTION, ANSWER)]
    assert len(fake_api.requests) == 1


def test_the_line_needs_no_more_threads_once_the_page_starts(monkeypatch, fake_api):
    monkeypatch.setattr("helpdeskly.web.replies.KEEP_EVERY_SECONDS", 0.05)
    kept, taken = threading.Event(), []

    def take(*args):
        # It ends only if the messages are kept meanwhile, in the other thread.
        taken.append(kept.wait(timeout=5))

    def keep(db, messages):
        kept.set()
        return []

    def no_more_threads(thread):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(replies, "take_message", take)
    monkeypatch.setattr(replies, "keep", keep)

    async def run(chats):
        with monkeypatch.context() as patch:
            patch.setattr(threading.Thread, "start", no_more_threads)
            chats.start()
            await asyncio.sleep(0.5)
            await chats.close()

    with (
        storage.open_database() as db,
        open_tracer() as tracer,
        open_metrics(db) as metrics,
    ):
        asyncio.run(run(replies.Chats(db, payments(FakeStripe()), tracer, metrics)))

    assert taken[0]


def test_the_messages_are_kept_soon_after_a_try_that_failed(
    fake_api, browser, monkeypatch
):
    tries = []

    def keep(db, messages):
        tries.append(time.monotonic())
        if len(tries) == 1:
            raise psycopg.OperationalError("connection refused")
        return list(messages)

    monkeypatch.setattr(replies, "keep", keep)
    deadline = time.monotonic() + 20
    while len(tries) < 2:
        assert time.monotonic() < deadline, "The messages were not kept again"
        time.sleep(0.02)

    # Each try can take 5 seconds to fail, and both fit in the 15 of the message.
    assert tries[1] - tries[0] < 2


def test_the_messages_are_kept_when_every_other_thread_is_busy(monkeypatch, fake_api):
    monkeypatch.setattr("helpdeskly.web.replies.KEEP_EVERY_SECONDS", 0.05)
    done = threading.Event()

    async def keep_while_busy(chats, kept):
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(1))
        busy = loop.run_in_executor(None, done.wait, 10)
        chats.start()
        try:
            async with asyncio.timeout(5):
                await kept.wait()
        finally:
            done.set()
            await busy
            await chats.close()

    async def run():
        kept, loop = asyncio.Event(), asyncio.get_running_loop()

        def keep(db, messages):
            loop.call_soon_threadsafe(kept.set)
            return []

        monkeypatch.setattr(replies, "keep", keep)
        with (
            storage.open_database() as db,
            open_tracer() as tracer,
            open_metrics(db) as metrics,
        ):
            chats = replies.Chats(db, payments(FakeStripe()), tracer, metrics)
            await keep_while_busy(chats, kept)

    asyncio.run(run())


def test_a_message_taken_while_the_page_stops_goes_back_to_the_line(
    fake_api, shop, browser, monkeypatch
):
    taking, take = threading.Event(), replies.take_message

    def slow_take(*args):
        if (message := take(*args)) is not None:
            taking.set()
            time.sleep(1)
        return message

    monkeypatch.setattr(replies, "take_message", slow_take)
    time.sleep(1.2)
    send(browser)
    assert taking.wait(timeout=10)
    shop.stop()

    with storage.open_database() as db:
        assert count_waiting(db) == 1
    assert fake_api.requests == []


def test_a_reply_saved_while_the_page_is_read_is_not_taken_for_a_failure(
    fake_api, browser, monkeypatch
):
    fake_api.ready.clear()
    fake_api.reply(reply(ANSWER))
    send(browser)
    read = replies.page_of

    def read_and_then_answer(*args):
        page = read(*args)
        with storage.open_database() as db, db.connection() as conn:
            conn.execute("DELETE FROM unanswered_messages")
        return page

    monkeypatch.setattr(replies, "page_of", read_and_then_answer)

    assert conversation(browser)["answering"]


def test_a_reply_that_another_copy_saves_is_counted_only_there(
    fake_api, numbers, shop, browser, monkeypatch
):
    monkeypatch.setattr(replies, "save_reply", lambda *args: False)
    fake_api.reply(reply(ANSWER))
    send(browser)
    wait_for_requests(fake_api, 1)
    shop.stop()

    assert numbers.metrics["helpdeskly.replies", "answered"] == 0
    assert numbers.metrics["helpdeskly.replies", "failed"] == 0


def stop_claude_code(stop):
    # The newest one: another that an earlier test stopped may still be listed.
    newest = subprocess.run(
        ["pgrep", "-n", "-P", str(os.getpid()), "claude"],
        capture_output=True,
        text=True,
    ).stdout
    os.kill(int(newest), stop)


@pytest.mark.parametrize("stop", [signal.SIGINT, signal.SIGKILL])
def test_a_reply_is_written_again_when_claude_code_is_stopped(fake_api, browser, stop):
    fake_api.hold_from = 1
    fake_api.reply(reply("Never read."))
    send(browser)
    wait_for_requests(fake_api, 1)

    fake_api.hold_from = None
    fake_api.reply(reply(ANSWER))
    stop_claude_code(stop)
    fake_api.ready.set()

    assert answered(browser) == [(QUESTION, ANSWER)]


@pytest.mark.parametrize(
    ("attempts", "minutes_ago", "answer"),
    [
        (MAX_ATTEMPTS - 1, 59, ANSWER),
        (MAX_ATTEMPTS, 0, None),
        (0, 61, None),
    ],
    ids=["answered", "too many attempts", "too late"],
)
def test_a_waiting_message_is_not_answered_for_ever(
    fake_api, shop, browser, attempts, minutes_ago, answer
):
    fake_api.reply(FakeError(400, "invalid_request_error", "Bad request"))
    chat(browser, QUESTION)
    shop.stop()
    with storage.open_database() as db, db.connection() as conn:
        conn.execute(
            "INSERT INTO unanswered_messages "
            "(message_id, session_id, last_entry_id, attempts) "
            "SELECT id, session_id, 0, %s FROM web_messages",
            (attempts,),
        )
        conn.execute(
            "UPDATE web_messages SET stored_at = now() + %s::interval",
            (f"-{minutes_ago} minutes",),
        )
    fake_api.reply(reply(ANSWER))

    shop.start()

    assert answered(browser) == [(QUESTION, answer)]
    with storage.open_database() as db:
        assert count_waiting(db) == 0


@pytest.fixture
def one_place(monkeypatch):
    """Let the page write one reply at a time. It goes before browser."""
    monkeypatch.setattr("helpdeskly.web.replies.MAX_REPLIES", 1)


@pytest.fixture
def customers(shop_url):
    """Three customers, each in a browser of their own."""
    browsers = [httpx2.Client(base_url=shop_url, timeout=30) for _ in range(3)]
    yield browsers
    for browser in browsers:
        browser.close()


def test_customers_wait_in_line_and_see_how_many_are_before_them(
    one_place, fake_api, customers
):
    fake_api.ready.clear()
    fake_api.reply(reply("First."), reply("Second."), reply("Third."))
    first, second, third = customers
    for customer in customers:
        send(customer)
    follows = follow(second), follow(third)
    seen = [next(events) for events in follows]
    wait_for_requests(fake_api, 1)
    time.sleep(0.2)
    assert len(fake_api.requests) == 1

    fake_api.ready.set()

    assert seen == [("waiting", {"ahead": 0}), ("waiting", {"ahead": 1})]
    assert next(follows[1]) == ("waiting", {"ahead": 0})
    assert [answered(customer) for customer in customers] == [
        [(QUESTION, "First.")],
        [(QUESTION, "Second.")],
        [(QUESTION, "Third.")],
    ]


def test_the_page_answers_when_the_server_can_start_no_more_threads(
    browser, monkeypatch
):
    def no_more_threads(thread):
        raise RuntimeError("can't start new thread")

    # The server needs threads again to stop.
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", no_more_threads)

        assert conversation(browser) == {"messages": [], "answering": False}
        assert list(follow(browser)) == [("end", {})]


def test_a_customer_is_turned_away_when_the_line_is_full_and_counted(
    one_place, monkeypatch, fake_api, numbers, shop, customers
):
    monkeypatch.setattr("helpdeskly.web.replies.MAX_WAITING", 1)
    fake_api.ready.clear()
    fake_api.reply(reply(ANSWER), reply(ANSWER), reply(ORDER_ANSWER))
    *inside, late = customers
    for customer in inside:
        send(customer)
        wait_for_requests(fake_api, 1)

    response = late.post("/api/messages", json={"text": QUESTION})

    assert response.status_code == 503
    assert response.headers["retry-after"] == str(RETRY_AFTER_SECONDS)
    fake_api.ready.set()
    for customer in inside:
        answered(customer)
    assert chat(late, QUESTION) == [(QUESTION, ORDER_ANSWER)]
    shop.stop()
    assert numbers.metrics["helpdeskly.replies", "answered"] == 3
    assert numbers.metrics["helpdeskly.replies", "failed"] == 1


def test_a_conversation_takes_so_many_messages_an_hour(fake_api, browser):
    fake_api.reply(reply(ANSWER), reply(ORDER_ANSWER))
    chat(browser, QUESTION)
    with storage.open_database() as db, db.connection() as conn:
        conn.cursor().executemany(
            "INSERT INTO web_messages (session_id, question, reply) "
            "SELECT session_id, question, reply FROM web_messages WHERE id = %s",
            [(1,)] * (MAX_MESSAGES_PER_HOUR - 1),
        )

    response = browser.post("/api/messages", json={"text": FOLLOW_UP})

    assert response.status_code == 429
    with storage.open_database() as db, db.connection() as conn:
        conn.execute(
            "UPDATE web_messages SET stored_at = now() - interval '61 minutes' "
            "WHERE id = 1"
        )
    assert chat(browser, FOLLOW_UP)[-1] == (FOLLOW_UP, ORDER_ANSWER)


def test_the_page_waits_longer_than_the_terminal_for_a_busy_api(
    fake_api, browser, monkeypatch
):
    monkeypatch.setattr("helpdeskly.web.replies.API_RETRIES", API_RETRIES)
    busy = FakeError(429, "rate_limit_error", "Too many requests")
    fake_api.reply(*[busy] * (MAX_RETRIES + 1), reply(ANSWER))

    assert chat(browser, QUESTION) == [(QUESTION, ANSWER)]


def test_a_refund_that_waits_for_stripe_does_not_stop_the_page(
    fake_api, shop, browser, monkeypatch
):
    with storage.open_database() as db, db.connection() as conn:
        total = get_order(conn, 1045).total_cents
        set_payment(db, 1045, shop.stripe.add_payment(total))
    asked, answer = threading.Event(), threading.Event()
    request = shop.stripe.request

    def slow_request(*args, **kwargs):
        asked.set()
        answer.wait(timeout=10)
        return request(*args, **kwargs)

    monkeypatch.setattr(shop.stripe, "request", slow_request)
    fake_api.reply(
        tool_call(refund_order_call("toolu_01A", 1045)), reply("It is refunded.")
    )
    send(browser, REFUND_REQUEST)
    assert asked.wait(timeout=10)

    assert browser.get("/", timeout=2).status_code == 200

    answer.set()
    assert answered(browser) == [(REFUND_REQUEST, "It is refunded.")]


def test_the_emails_of_a_conversation_count_across_its_messages(fake_api, browser):
    for number in range(4):
        call = find_order_call(f"toolu_0{number}", 1042, f"guess{number}@example.com")
        fake_api.reply(tool_call(call), reply("Not found."))

    chat(browser, *["Try another email."] * 4)

    results = [
        json.dumps(request["messages"][-1]["content"])
        for request in fake_api.requests[1::2]
    ]
    denied = [too_many_emails_message() in result for result in results]
    assert denied == [False, False, False, True]


def test_a_long_conversation_is_summarized_before_the_next_message(fake_api, browser):
    long = {"input_tokens": 150_000, "output_tokens": 1}
    summary = reply("<summary>\nAsked for order 1042.\n</summary>")
    fake_api.reply(reply(ANSWER, long), summary, reply(ORDER_ANSWER))

    chat(browser, QUESTION, FOLLOW_UP)

    [_, summarize, last] = fake_api.requests
    assert COMPACTION_INSTRUCTIONS in json.dumps(summarize["messages"][-1])
    assert spoken(last)[-1][-2:] == [
        returns_policy_document(),
        {"type": "text", "text": FOLLOW_UP},
    ]


@pytest.fixture
def traces(fake_api, monkeypatch):
    """Send the traces of the page to a fake collector. Ask for it before the page."""
    collector = FakeCollector()
    monkeypatch.setenv(ENDPOINT_VARIABLE, collector.url)
    collector.start()
    yield collector
    collector.stop()


def test_a_trace_says_where_the_time_of_a_reply_went(fake_api, traces, shop, browser):
    fake_api.reply(tool_call(change_address_call("toolu_01A")), reply(ANSWER))
    send(browser, CHANGE_REQUEST)
    change = next(data for name, data in follow(browser) if name == "confirm")
    time.sleep(0.5)
    browser.post("/api/decisions", json={"id": change["id"], "confirmed": True})
    answered(browser)
    shop.stop()

    names = {span.span_id: span.name for span in traces.spans}
    assert sorted(
        (names.get(span.parent_span_id, ""), span.name) for span in traces.spans
    ) == [
        ("", "reply"),
        ("claude_code.interaction", "claude_code.llm_request"),
        ("claude_code.interaction", "claude_code.llm_request"),
        ("claude_code.interaction", "claude_code.tool"),
        ("claude_code.tool", "claude_code.tool.blocked_on_user"),
        ("claude_code.tool", "claude_code.tool.execution"),
        ("reply", "claude_code.interaction"),
        ("reply", "wait in line"),
    ]
    assert len({span.trace_id for span in traces.spans}) == 1
    [answer] = [span for span in traces.spans if span.name == "reply"]
    ids = {item.key: item.value.string_value for item in answer.attributes}
    assert [ids["gen_ai.conversation.id"]] == conversation_ids()
    [waited] = [span for span in traces.spans if span.name.endswith("blocked_on_user")]
    assert waited.end_time_unix_nano - waited.start_time_unix_nano >= 0.5e9


def test_a_trace_has_nothing_the_customer_or_claude_wrote(
    fake_api, traces, shop, browser
):
    fake_api.reply(
        tool_call(find_order_call("toolu_01A", 1044, "marco.rossi@example.com")),
        tool_call(change_address_call("toolu_01B")),
        reply(ORDER_ANSWER),
    )
    send(browser, CHANGE_REQUEST)
    change = next(data for name, data in follow(browser) if name == "confirm")
    browser.post("/api/decisions", json={"id": change["id"], "confirmed": True})
    answered(browser)
    shop.stop()

    sent = b"".join(traces.received)
    assert sent.count(b"claude_code.tool.execution") == 2
    cookie = browser.cookies["helpdeskly_conversation"]
    for private in (
        CHANGE_REQUEST,
        "marco.rossi",
        MARCO_ADDRESS,
        NEW_ADDRESS,
        ORDER_ANSWER,
        cookie,
    ):
        assert private.encode() not in sent


def test_a_trace_shows_the_time_in_the_line(
    fake_api, traces, one_place, shop, customers
):
    fake_api.ready.clear()
    fake_api.reply(reply(ANSWER), reply(ANSWER))
    for customer in customers[:2]:
        send(customer)
    fake_api.ready.set()
    for customer in customers[:2]:
        answered(customer)
    shop.stop()

    replies = [span for span in traces.spans if span.name == "reply"]
    first, second = [
        next(
            span
            for span in traces.spans
            if span.name == "wait in line" and span.parent_span_id == answer.span_id
        )
        for answer in replies
    ]
    assert second.end_time_unix_nano > first.end_time_unix_nano
    for waiting, answer in zip((first, second), replies, strict=True):
        assert waiting.start_time_unix_nano == answer.start_time_unix_nano


def test_a_trace_without_a_reply_is_marked_as_an_error(fake_api, traces, shop, browser):
    fake_api.reply(FakeError(401, "authentication_error", "invalid x-api-key"))
    chat(browser, QUESTION)
    shop.stop()

    [answer] = [span for span in traces.spans if span.name == "reply"]
    assert answer.status.code == Status.STATUS_CODE_ERROR


def test_customers_get_their_reply_when_the_traces_cannot_be_sent(
    fake_api, traces, shop, browser
):
    traces.stop()
    fake_api.reply(reply(ANSWER))

    assert chat(browser, QUESTION) == [(QUESTION, ANSWER)]


def test_nothing_is_traced_until_someone_says_where_to_send_it(fake_api):
    with open_tracer() as tracer, tracer.start_as_current_span("reply") as span:
        assert not span.is_recording()
        assert claude_code_environment() == {}


def test_a_customer_without_a_reply_is_counted(fake_api, numbers, shop, browser):
    fake_api.reply(
        reply(ANSWER), FakeError(401, "authentication_error", "invalid x-api-key")
    )
    chat(browser, QUESTION, FOLLOW_UP)
    shop.stop()

    assert numbers.metrics["helpdeskly.replies", "answered"] == 1
    assert numbers.metrics["helpdeskly.replies", "failed"] == 1


def test_a_tool_that_fails_is_counted_although_the_customer_gets_a_reply(
    fake_api, numbers, shop, browser
):
    # The test orders have no payment until the checkout runs.
    fake_api.reply(
        tool_call(refund_order_call("toolu_01A", 1045)),
        reply("A person from the team will check it."),
    )

    chat(browser, REFUND_REQUEST)
    shop.stop()

    assert numbers.metrics["helpdeskly.replies", "answered"] == 1
    assert numbers.metrics["helpdeskly.tool.failures", "refund_order"] == 1


def test_customers_are_counted_when_the_database_takes_no_more(
    fake_api, numbers, shop, browser, monkeypatch
):
    def refused(*args):
        raise psycopg.DataError("PostgreSQL does not take this")

    fake_api.reply(reply(ANSWER))
    monkeypatch.setattr("helpdeskly.web.replies.save_reply", refused)
    assert chat(browser, QUESTION) == [(QUESTION, None)]

    for step in ("add_message", "messages_in_last_hour", "web_conversation"):
        monkeypatch.setattr(replies, step, refused)
        # The server hangs up after an error, so each message calls again.
        response = browser.post(
            "/api/messages", json={"text": QUESTION}, headers={"Connection": "close"}
        )
        assert response.status_code == 500

    shop.stop()
    assert numbers.metrics["helpdeskly.replies", "failed"] == 4


def measures():
    """What the page saved of each reply: its cost, its first text and its end."""
    with storage.open_database() as db, db.connection() as conn:
        rows = conn.execute(
            "SELECT microdollars, first_text_seconds, seconds FROM reply_measures "
            "ORDER BY message_id"
        ).fetchall()
    return [tuple(row.values()) for row in rows]


def test_each_message_is_saved_with_only_its_own_cost_and_wait(
    fake_api, numbers, shop, browser, monkeypatch
):
    monkeypatch.setattr("helpdeskly.web.metrics.SLOW_SECONDS", 0)
    unfinished = claude_response([], stop_reason="refusal")
    fake_api.reply(
        tool_call(find_order_call("toolu_01A", 1042)),
        reply(ANSWER),
        reply(ORDER_ANSWER),
        *[unfinished] * 2,
    )

    chat(browser, QUESTION, FOLLOW_UP, QUESTION)
    shop.stop()

    # Each response costs 640 millionths of a dollar: 120 tokens read, 40 written.
    [two_requests, one_request, failed] = measures()
    assert [row[0] for row in (two_requests, one_request, failed)] == [1280, 640, 1280]
    for _, first_text, total in (two_requests, one_request):
        assert 0 < first_text <= total
    assert failed[1] is None
    assert numbers.metrics["helpdeskly.cost.dollars", "Reply"] == pytest.approx(0.0032)
    assert numbers.metrics["helpdeskly.replies.slow",] == 2


def test_what_claude_code_spent_before_it_fell_is_counted(fake_api, shop, browser):
    fake_api.hold_from = 2
    fake_api.reply(tool_call(find_order_call("toolu_01A", 1042)), reply("Never read."))
    send(browser)
    wait_for_requests(fake_api, 2)

    fake_api.hold_from = None
    fake_api.reply(reply(ANSWER))
    stop_claude_code(signal.SIGKILL)
    fake_api.ready.set()
    answered(browser)
    shop.stop()

    # The response before the fall and the one that answered, 640 each.
    assert [row[0] for row in measures()] == [1280]


def test_the_wait_leaves_out_what_the_customer_takes_to_confirm(
    fake_api, shop, browser, monkeypatch
):
    monkeypatch.setattr("helpdeskly.web.replies.CONFIRM_SECONDS", 3)
    fake_api.reply(tool_call(change_address_call("toolu_01A")), reply("Not changed."))

    started = time.monotonic()
    chat(browser, CHANGE_REQUEST)
    lived = time.monotonic() - started
    shop.stop()

    [(_, first_text, total)] = measures()
    assert lived > 3
    assert first_text <= total < lived - 2.5


def test_a_reply_is_not_lost_when_its_measures_cannot_be_saved(
    fake_api, shop, browser, monkeypatch, caplog
):
    def full_disk(*args):
        raise psycopg.OperationalError("database or disk is full")

    monkeypatch.setattr("helpdeskly.web.replies.save_measures", full_disk)
    fake_api.reply(reply(ANSWER), reply(ORDER_ANSWER))

    assert chat(browser, QUESTION, FOLLOW_UP) == [
        (QUESTION, ANSWER),
        (FOLLOW_UP, ORDER_ANSWER),
    ]
    shop.stop()
    assert "What a reply cost was not saved" in caplog.messages


def test_a_reply_of_a_model_without_a_price_is_said_in_the_log(
    fake_api, shop, browser, caplog, monkeypatch
):
    # The model that answers what the first one declines, as if it were new.
    monkeypatch.delitem(PRICES, "claude-sonnet-5")
    refusal = claude_response(
        [],
        stop_reason="refusal",
        stop_details={"type": "refusal", "category": "cyber", "explanation": None},
    )
    fake_api.reply(*[refusal] * 2, {**reply(ANSWER), "model": "claude-sonnet-5"})

    chat(browser, QUESTION)
    shop.stop()

    assert (
        "No price for claude-sonnet-5 in observability/pricing.py: the cost leaves it out."
    ) in caplog.messages


def test_a_ticket_is_counted_at_its_cost(busy_shop, fake_api, numbers, shop, browser):
    fake_api.reply(reply(ANSWER), written_ticket())
    chat(browser, QUESTION)
    stop_writing()
    tickets(1)
    shop.stop()

    # The model of the fake reply, and not the one asked for, sets the price.
    assert numbers.metrics["helpdeskly.cost.dollars", "Ticket"] == pytest.approx(
        0.00064
    )