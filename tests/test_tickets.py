import json
from contextlib import closing

import pydantic
import pytest
from fakes import (
    ANSWER,
    CITED_ANSWER,
    QUESTION,
    REQUEST_ID,
    TICKET,
    api_error,
    cited_reply,
    claude_response,
    fake_client,
    ticket_response,
)

from helpdeskly import storage
from helpdeskly.cli import main
from helpdeskly.ticket_writer import TICKET_FORMAT, TICKET_SYSTEM_PROMPT
from helpdeskly.tickets import Category, Ticket

RETURN_TICKET = Ticket(
    category=Category.RETURN,
    order_numbers=[1043, 1043, 1042],
    language="es",
    needs_person=False,
    summary="Asked to return order 1043; told it can be returned until 24 December.",
)


def test_the_ticket_has_exactly_these_fields_and_categories():
    assert list(Ticket.model_fields) == [
        "category",
        "order_numbers",
        "language",
        "needs_person",
        "summary",
    ]
    assert list(Category) == ["order", "shipping", "return", "other"]


def test_a_ticket_needs_a_two_letter_language_code():
    with pytest.raises(pydantic.ValidationError, match="language"):
        Ticket.model_validate({**RETURN_TICKET.model_dump(), "language": "Spanish"})


def test_a_category_that_differs_only_in_case_is_accepted():
    ticket = Ticket.model_validate({**RETURN_TICKET.model_dump(), "category": "Return"})

    assert ticket.category is Category.RETURN


def test_add_ticket_saves_each_order_number_once():
    with closing(storage.connect()) as conn:
        ticket_id = storage.add_ticket(conn, "¿Puedo devolverlo?", "Sí.", RETURN_TICKET)
        rows = conn.execute(
            "SELECT order_number FROM ticket_orders WHERE ticket_id = ? "
            "ORDER BY order_number",
            (ticket_id,),
        ).fetchall()

    assert [row["order_number"] for row in rows] == [1042, 1043]


def test_tickets_counts_them_by_category_and_who_needs_a_person(capsys):
    shipping = RETURN_TICKET.model_copy(
        update={"category": Category.SHIPPING, "needs_person": True}
    )
    with closing(storage.connect()) as conn:
        for ticket in (RETURN_TICKET, RETURN_TICKET, shipping):
            storage.add_ticket(conn, "Question", "Reply", ticket)

    exit_code = main(["tickets"])

    assert exit_code == 0
    assert capsys.readouterr().out == (
        "Tickets: 3\n"
        "  order: 0\n"
        "  shipping: 1\n"
        "  return: 2\n"
        "  other: 0\n"
        "Need a person: 1\n"
    )


def test_ask_files_the_ticket_with_the_reply_alone(api_key):
    requests = []
    client = fake_client([cited_reply(), ticket_response()], requests)

    main(["ask", QUESTION], client=client)

    ticket_request = json.loads(requests[1].content)
    assert ticket_request["messages"][0]["content"].endswith(
        f"<reply>\n{CITED_ANSWER}\n</reply>"
    )
    with closing(storage.connect()) as conn:
        (reply,) = conn.execute("SELECT reply FROM tickets").fetchone()
    assert reply == CITED_ANSWER


def test_ask_files_a_ticket_for_the_conversation(api_key):
    requests = []
    reply = claude_response([{"type": "text", "text": ANSWER}])
    client = fake_client([reply, ticket_response()], requests)

    exit_code = main(["ask", QUESTION], client=client)

    assert exit_code == 0
    assert json.loads(requests[1].content) == {
        "model": "claude-opus-5-5",
        "max_tokens": 16000,
        "system": TICKET_SYSTEM_PROMPT,
        "messages": [
            {
                "role": "user",
                "content": (
                    f"<customer_message>\n{QUESTION}\n</customer_message>\n\n"
                    f"<reply>\n{ANSWER}\n</reply>"
                ),
            }
        ],
        "output_config": {"effort": "low", "format": TICKET_FORMAT},
        "fallbacks": "default",
    }
    with closing(storage.connect()) as conn:
        row = conn.execute("SELECT * FROM tickets").fetchone()
        order_numbers = conn.execute("SELECT order_number FROM ticket_orders")
        assert [number for (number,) in order_numbers] == [1042]
    assert dict(row) | {"created_at": None} == {
        "id": 1,
        "created_at": None,
        "question": QUESTION,
        "reply": ANSWER,
        "category": "order",
        "language": "en",
        "needs_person": 1,
        "summary": TICKET["summary"],
    }


def assert_no_ticket_filed(capsys, exit_code, reason):
    output = capsys.readouterr()
    assert exit_code == 1
    assert output.out == ANSWER + "\n"
    assert output.err == f"No ticket filed. {reason}\n"
    with closing(storage.connect()) as conn:
        assert sum(storage.count_tickets(conn).values()) == 0


def test_ask_keeps_the_reply_when_the_ticket_cannot_be_filed(api_key, capsys):
    requests = []
    reply = claude_response([{"type": "text", "text": ANSWER}])
    rejected = api_error(401, "authentication_error", "invalid x-api-key")
    client = fake_client([reply, rejected], requests)

    exit_code = main(["ask", QUESTION], client=client)

    assert len(requests) == 2
    reason = (
        "The API key was rejected. Check ANTHROPIC_API_KEY in .env. "
        f"Request id: {REQUEST_ID}"
    )
    assert_no_ticket_filed(capsys, exit_code, reason)


def test_ask_keeps_the_reply_when_claude_declines_the_ticket(api_key, capsys):
    reply = claude_response([{"type": "text", "text": ANSWER}])
    declined = ticket_response(stop_reason="refusal", content=[])
    client = fake_client([reply, declined], [])

    exit_code = main(["ask", QUESTION], client=client)

    reason = "Claude did not finish the ticket (stop_reason: refusal)."
    assert_no_ticket_filed(capsys, exit_code, reason)


def test_ask_keeps_the_reply_when_the_ticket_is_cut_off(api_key, capsys):
    reply = claude_response([{"type": "text", "text": ANSWER}])
    content = [{"type": "text", "text": '{"category": "order", "order_nu'}]
    cut_off = ticket_response(stop_reason="max_tokens", content=content)
    client = fake_client([reply, cut_off], [])

    exit_code = main(["ask", QUESTION], client=client)

    reason = "The ticket was cut off: it reached the limit of 16000 tokens."
    assert_no_ticket_filed(capsys, exit_code, reason)


def test_ask_keeps_the_reply_when_the_ticket_is_not_valid(api_key, capsys):
    reply = claude_response([{"type": "text", "text": ANSWER}])
    invalid = ticket_response({**TICKET, "language": "English"})
    client = fake_client([reply, invalid], [])

    exit_code = main(["ask", QUESTION], client=client)

    reason = (
        "The ticket Claude wrote is not valid: language: String should match "
        "pattern '^[a-z]{2}$'."
    )
    assert_no_ticket_filed(capsys, exit_code, reason)


def test_ask_files_the_ticket_a_fallback_model_wrote(api_key):
    reply = claude_response([{"type": "text", "text": ANSWER}])
    fallback = {
        "type": "fallback",
        "from": {"model": "claude-opus-5-5"},
        "to": {"model": "claude-opus-4-8"},
        "trigger": {"type": "refusal", "category": "cyber"},
    }
    content = [fallback, {"type": "text", "text": json.dumps(TICKET)}]
    client = fake_client([reply, ticket_response(content=content)], [])

    exit_code = main(["ask", QUESTION], client=client)

    assert exit_code == 0
    with closing(storage.connect()) as conn:
        assert storage.count_tickets(conn)[Category.ORDER] == 1