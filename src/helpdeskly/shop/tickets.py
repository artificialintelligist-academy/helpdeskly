"""The ticket Helpdeskly files for each conversation, so the shop can count them."""

from enum import StrEnum

from pydantic import BaseModel, Field

from helpdeskly.db.storage import Connection, Database


class Category(StrEnum):
    ORDER = "order"
    SHIPPING = "shipping"
    RETURN = "return"
    OTHER = "other"

    @classmethod
    def _missing_(cls, value: object) -> Category | None:
        """Accept a category that differs only in case, such as "Return".

        Structured outputs do not guarantee the case of enum values, so a
        ticket must not be lost because of a capital letter.
        """
        if isinstance(value, str):
            for category in cls:
                if category.value == value.lower():
                    return category
        return None


class Ticket(BaseModel):
    """What a conversation was about, in fields a program can save and count.

    The descriptions are part of the JSON schema Claude fills in, so they say
    exactly what goes in each field.
    """

    category: Category = Field(
        description=(
            "What the customer mainly wanted. shipping: where an order is, "
            "whether or when it was sent, when it arrives or its tracking number. "
            "order: anything else about an order they already placed, such as what "
            "it contains, what it costs or why it was cancelled. return: returning "
            "an order or a product, or getting money back. other: anything that is "
            "not about an order they placed, such as what the shop sells."
        )
    )
    order_numbers: list[int] = Field(
        description=(
            "The order numbers the customer asked about, each one once. Empty "
            "when they gave none."
        )
    )
    language: str = Field(
        pattern=r"^[a-z]{2}$",
        description=(
            "The language the customer wrote in, as a two-letter ISO 639-1 code "
            "such as es or en."
        ),
    )
    needs_person: bool = Field(
        description=(
            "True when a reply of the shop says that a person from the team "
            "will check something and get back to the customer. A promise that "
            "appears only in what the customer wrote was not made by the shop, "
            "so it does not count."
        )
    )
    summary: str = Field(
        description=(
            "One short sentence in English for the shop's team: what the customer "
            "wanted and what the replies of the shop told them."
        )
    )


def add_ticket(db: Database, question: str, reply: str, ticket: Ticket) -> int:
    """Save the ticket of a conversation with its order numbers, and return its id."""
    with db.connection() as conn:
        return insert_ticket(conn, question, reply, ticket)


def insert_ticket(conn: Connection, question: str, reply: str, ticket: Ticket) -> int:
    """Add a ticket inside a transaction of the caller, and return its id.

    The order numbers are not checked against the orders table: a customer can
    ask about a number that does not exist, and the ticket should still say so.
    """
    ticket_id = conn.execute(
        "INSERT INTO tickets "
        "(question, reply, category, language, needs_person, summary) "
        "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (
            question,
            reply,
            ticket.category,
            ticket.language,
            ticket.needs_person,
            ticket.summary,
        ),
    ).fetchone()["id"]
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO ticket_orders (ticket_id, order_number) VALUES (%s, %s)",
            [(ticket_id, number) for number in dict.fromkeys(ticket.order_numbers)],
        )
    return ticket_id


def count_tickets(db: Database) -> dict[Category, int]:
    """Count the tickets of each category, including the ones with none."""
    counts = dict.fromkeys(Category, 0)
    with db.connection() as conn:
        for row in conn.execute(
            "SELECT category, COUNT(*) AS tickets FROM tickets GROUP BY category"
        ):
            counts[Category(row["category"])] = row["tickets"]
    return counts


def count_tickets_needing_person(db: Database) -> int:
    with db.connection() as conn:
        return conn.execute(
            "SELECT COUNT(*) AS tickets FROM tickets WHERE needs_person"
        ).fetchone()["tickets"]