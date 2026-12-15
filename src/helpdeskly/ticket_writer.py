"""Ask Claude to fill in the ticket of a conversation, and check what it wrote."""

import time
from collections.abc import Sequence
from dataclasses import dataclass

import anthropic
import pydantic
from anthropic.types.beta import BetaMessage
from anthropic.types.beta.message_create_params import MessageCreateParamsNonStreaming

from helpdeskly.agent import SHOP_NAME
from helpdeskly.client import (
    FALLBACK_BETA,
    MAX_TOKENS,
    MODEL,
    Effort,
    log_usage,
    reply_text,
)
from helpdeskly.tickets import Ticket

TICKET_SYSTEM_PROMPT = f"""\
You file a ticket for each conversation of {SHOP_NAME}'s customer support. You \
get each message of the customer and the reply they were sent, in order. Fill \
in the ticket only from what they say: never guess."""
TICKET_FORMAT = {"type": "json_schema", "schema": anthropic.transform_schema(Ticket)}
TICKET_MODEL = MODEL
TICKET_EFFORT: Effort = "low"
TICKET_REQUEST = "Ticket"


class TicketNotFiled(Exception):
    """Claude's answer could not become a ticket. The message says why."""


@dataclass(frozen=True)
class Turn:
    """One message of the customer and the reply Helpdeskly printed for it."""

    question: str
    reply: str


def ticket_request(
    turns: Sequence[Turn], model: str = TICKET_MODEL
) -> MessageCreateParamsNonStreaming:
    """The request that asks Claude to fill in the ticket of a conversation.

    Claude gets every message of the customer and its reply, in order. They
    come from Helpdeskly's own record of the conversation, never from a
    summary, so the ticket covers the whole conversation. The API makes
    Claude's answer follow the ticket's JSON schema.

    The request does not use the cache. Almost all of it is the conversation,
    which no other ticket shares, so it would be written to the cache and
    never read back.

    Helpdeskly sends it with the default model, and the evals send the same
    request to other models, in a Message Batch.
    """
    conversation = "\n\n".join(
        f"<customer_message>\n{turn.question}\n</customer_message>\n\n"
        f"<reply>\n{turn.reply}\n</reply>"
        for turn in turns
    )
    return {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "system": TICKET_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": conversation}],
        "output_config": {"effort": TICKET_EFFORT, "format": TICKET_FORMAT},
    }


def write_ticket(client: anthropic.Anthropic, turns: Sequence[Turn]) -> Ticket:
    """Ask Claude to fill in the ticket of a conversation, and check it.

    The request has a fallback model in case Claude declines. It is not
    streamed: when a fallback model takes over a request that is not
    streamed, the API leaves out what the declining model had written, so
    the text of the response is the fallback model's whole answer.
    """
    started = time.perf_counter()
    message = client.beta.messages.create(
        **ticket_request(turns), fallbacks="default", betas=[FALLBACK_BETA]
    )
    log_usage(TICKET_REQUEST, message, started)
    return read_ticket(message)


def read_ticket(message: BetaMessage) -> Ticket:
    """The ticket Claude wrote in its answer, once checked.

    The API makes Claude's answer follow the ticket's JSON schema, except
    when Claude declines or runs out of tokens, so the stop reason is checked
    first. Pydantic then checks the answer again, including the rules the SDK
    moved into the field descriptions instead of sending them, such as the
    language code pattern. Any of these problems raises TicketNotFiled.
    """
    if message.stop_reason == "max_tokens":
        raise TicketNotFiled(
            f"The ticket was cut off: it reached the limit of {MAX_TOKENS} tokens."
        )
    if message.stop_reason != "end_turn":
        raise TicketNotFiled(
            f"Claude did not finish the ticket (stop_reason: {message.stop_reason})."
        )
    try:
        return Ticket.model_validate_json(reply_text(message))
    except pydantic.ValidationError as error:
        raise TicketNotFiled(
            f"The ticket Claude wrote is not valid: {validation_problems(error)}."
        ) from error


def validation_problems(error: pydantic.ValidationError) -> str:
    """Say in a few words which fields of the ticket failed, and why."""
    return "; ".join(
        f"{'.'.join(str(part) for part in problem['loc']) or 'ticket'}: "
        f"{problem['msg']}"
        for problem in error.errors(include_url=False)
    )