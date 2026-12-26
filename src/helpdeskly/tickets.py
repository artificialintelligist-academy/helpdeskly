"""The ticket Helpdeskly files for each conversation, so the shop can count them."""

from enum import StrEnum

from pydantic import BaseModel, Field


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