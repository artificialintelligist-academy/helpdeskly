"""The chat page: the real server and the real Claude Code, with a fake API."""

import asyncio
import json
import socket
import threading
import time
from contextlib import closing

import httpx2
import pytest
import uvicorn
from fake_api import FakeError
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
    shop_call,
    without_cache_control,
)

from helpdeskly import storage
from helpdeskly.agent import COMPACTION_INSTRUCTIONS
from helpdeskly.cli import main
from helpdeskly.client import make_client
from helpdeskly.guards import too_many_emails_message
from helpdeskly.policy import returns_policy_document
from helpdeskly.seed import MARCO_ADDRESS
from helpdeskly.web import MAX_MESSAGE_CHARACTERS, create_app, file_tickets

FOLLOW_UP = "And when will it arrive?"
CHANGE_REQUEST = "Please send order 1044 to Calle Mayor 5, 28013 Madrid."


@pytest.fixture
def shop_url(fake_api):
    """Serve the page of the test shop on a free port of this computer."""
    main(["seed"])
    config = uvicorn.Config(create_app(make_client(), payments()), log_level="warning")
    server = uvicorn.Server(config)
    with socket.create_server(("127.0.0.1", 0)) as listener:
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
        thread.start()
        while not server.started and thread.is_alive():
            time.sleep(0.01)
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        fake_api.ready.set()
        server.should_exit = True
        thread.join()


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


def follow(browser, last_event_id=0):
    """Follow the reply being written: each event comes as soon as it happens."""
    headers = {"Last-Event-ID": str(last_event_id)}
    request = browser.build_request("GET", "/api/reply", headers=headers)
    response = browser.send(request, stream=True)
    assert response.status_code == 200
    return events_of(response)


def events_of(response):
    with closing(response):
        event = {}
        for line in response.iter_lines():
            name, _, value = line.partition(": ")
            if line:
                event[name] = value
            elif event:
                yield event["event"], json.loads(event["data"]), event["id"]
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


def test_the_reply_comes_while_claude_writes_it(fake_api, browser):
    fake_api.ready.clear()
    fake_api.reply(tool_call(find_order_call("toolu_01A", 1042)), reply(ORDER_ANSWER))
    send(browser)
    events = follow(browser)
    fake_api.ready.set()

    assert [(name, data) for name, data, _ in events] == [
        ("start", {}),
        ("tool", {}),
        ("start", {}),
        ("text", {"text": ORDER_ANSWER}),
        ("end", {}),
    ]


def test_a_browser_that_lost_the_connection_goes_on_from_the_last_event(
    fake_api, browser
):
    fake_api.reply(tool_call(change_address_call("toolu_01A")), reply(ORDER_ANSWER))
    send(browser)
    all_events = follow(browser)
    seen = [next(all_events) for _ in range(3)]

    name, change, _ = next(follow(browser, last_event_id=seen[1][2]))

    assert [event[0] for event in seen] == ["start", "tool", "confirm"]
    assert (name, change) == ("confirm", seen[2][1])


@pytest.mark.parametrize(
    ("confirmed", "address"), [(True, NEW_ADDRESS), (False, MARCO_ADDRESS)]
)
def test_the_customer_confirms_a_change_in_the_page(
    fake_api, browser, confirmed, address
):
    fake_api.reply(tool_call(change_address_call("toolu_01A")), reply("Noted."))
    send(browser, CHANGE_REQUEST)
    events = follow(browser)
    change = next(data for name, data, _ in events if name == "confirm")

    decision = {"id": change.pop("id"), "confirmed": confirmed}
    assert browser.post("/api/decisions", json=decision).status_code == 204

    assert change == {
        "order_number": 1044,
        "old_address": MARCO_ADDRESS,
        "new_address": NEW_ADDRESS,
    }
    assert ("decided", {"id": decision["id"]}) in [event[:2] for event in events]
    assert answered(browser) == [(CHANGE_REQUEST, "Noted.")]
    with closing(storage.connect()) as conn:
        assert storage.get_order(conn, 1044).delivery_address == address


def test_a_change_nobody_confirms_is_not_made(fake_api, browser, monkeypatch):
    monkeypatch.setattr("helpdeskly.web.CONFIRM_SECONDS", 0.1)
    fake_api.reply(tool_call(change_address_call("toolu_01A")), reply("Not changed."))

    assert chat(browser, CHANGE_REQUEST) == [(CHANGE_REQUEST, "Not changed.")]
    with closing(storage.connect()) as conn:
        assert storage.get_order(conn, 1044).delivery_address == MARCO_ADDRESS


def test_a_decision_nobody_waits_for_is_refused(fake_api, browser):
    fake_api.ready.clear()
    fake_api.reply(reply(ANSWER))
    send(browser)

    response = browser.post("/api/decisions", json={"id": "made-up", "confirmed": True})

    assert response.status_code == 404


def test_a_conversation_gets_one_reply_at_a_time(fake_api, browser):
    fake_api.ready.clear()
    fake_api.reply(reply(ANSWER))
    send(browser)

    response = browser.post("/api/messages", json={"text": FOLLOW_UP})
    fake_api.ready.set()

    assert response.status_code == 409
    assert answered(browser) == [(QUESTION, ANSWER)]


@pytest.mark.parametrize("text", ["", " \n", "x" * 4001])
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
    monkeypatch.setattr("helpdeskly.web.TIDY_EVERY_SECONDS", 0.05)


def test_old_conversations_are_forgotten_while_the_page_runs(
    busy_shop, fake_api, browser
):
    fake_api.reply(reply(ANSWER))
    chat(browser, QUESTION)

    with closing(storage.connect()) as conn, conn:
        for table in ("conversation_entries", "web_messages"):
            conn.execute(f"UPDATE {table} SET stored_at = datetime('now', '-31 days')")

    deadline = time.monotonic() + 10
    while conversation(browser)["messages"]:
        assert time.monotonic() < deadline, "The conversation is still there"
        time.sleep(0.02)


def written_ticket(ticket=TICKET):
    return reply(json.dumps(ticket))


def stop_writing():
    """Make it an hour and a minute since the customers wrote their last message."""
    with closing(storage.connect()) as conn, conn:
        conn.execute(
            "UPDATE web_messages SET stored_at = datetime('now', '-61 minutes')"
        )


def tickets(count):
    """Wait until there are this many tickets, and return what each one covers."""
    deadline = time.monotonic() + 10
    with closing(storage.connect()) as conn:
        while True:
            with conn:
                rows = conn.execute("SELECT question, reply FROM tickets").fetchall()
            if len(rows) >= count:
                return [tuple(row) for row in rows]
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
    with closing(storage.connect()) as conn:
        with conn:
            conn.executemany(
                "INSERT INTO web_messages (session_id, question, reply, stored_at) "
                "VALUES (?, ?, ?, datetime('now', '-61 minutes'))",
                [("one", QUESTION, ANSWER), ("two", FOLLOW_UP, ORDER_ANSWER)],
            )
        fake_api.reply(answer, written_ticket(), answer)

        for _ in range(2):
            asyncio.run(file_tickets(conn, make_client()))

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


def test_messages_without_a_reply_get_no_ticket(busy_shop, fake_api, browser):
    fake_api.reply(*[FakeError(401, "authentication_error", "invalid x-api-key")] * 3)
    chat(browser, QUESTION)
    asked = len(fake_api.requests)

    stop_writing()
    time.sleep(0.2)

    assert len(fake_api.requests) == asked
    assert tickets(0) == []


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