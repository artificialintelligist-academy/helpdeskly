"""Answer a customer of the shop with a call to Claude that offers its tools."""

import anthropic
from anthropic.types.beta import BetaMessage

from helpdeskly.tools import TOOLS

MODEL = "claude-opus-5-5"
MAX_TOKENS = 16000
TIMEOUT_SECONDS = 60
CONNECT_TIMEOUT_SECONDS = 5
MAX_RETRIES = 2
FALLBACK_BETA = "server-side-fallback-2026-07-01"
SHOP_NAME = "Tostadero Norte"
SYSTEM_PROMPT = f"""\
You are Helpdeskly, the customer support assistant of {SHOP_NAME}, an online shop.
Reply in the customer's language, in a friendly and brief way.
To look up an order you need its order number and the email address used to \
place it. If the customer has not given both, ask for the missing one. Never \
guess them.
Only give order details that come from your tools. Never invent order details, \
dates or amounts. When your tools cannot answer, say that a person from the \
team will check and reply by email."""


def make_client(
    http_client: anthropic.DefaultHttpxClient | None = None,
) -> anthropic.Anthropic:
    """Create a client that retries passing failures and gives up on a silent API."""
    return anthropic.Anthropic(
        timeout=anthropic.Timeout(TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
        max_retries=MAX_RETRIES,
        http_client=http_client,
    )


def ask_claude(client: anthropic.Anthropic, question: str) -> BetaMessage:
    """Stream the reply to the customer's message, with a fallback if Claude declines.

    Streaming keeps data flowing while Claude works, so the timeout measures
    silence instead of the length of the whole reply.
    """
    with client.beta.messages.stream(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": question}],
        tools=TOOLS,
        fallbacks="default",
        betas=[FALLBACK_BETA],
    ) as stream:
        return stream.get_final_message()


def reply_text(message: BetaMessage) -> str:
    """Join the text blocks of a response, skipping thinking and fallback blocks."""
    return "".join(block.text for block in message.content if block.type == "text")


def requested_tools(message: BetaMessage) -> list[str]:
    """Name the tools Claude asked to run, in the order it asked for them."""
    return [block.name for block in message.content if block.type == "tool_use"]


def answered_by_fallback(message: BetaMessage) -> bool:
    """Tell whether a fallback model, not the requested one, wrote the reply."""
    fallback_ran = any(
        iteration.type == "fallback_message"
        for iteration in message.usage.iterations or []
    )
    return fallback_ran and message.stop_reason != "refusal"