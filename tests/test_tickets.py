from contextlib import closing

import pydantic
import pytest

from helpdeskly import main, storage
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