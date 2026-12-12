"""Answer a customer of the shop with a single call to Claude."""

import anthropic
from anthropic.types import Message

MODEL = "claude-opus-5-5"
MAX_TOKENS = 16000
SHOP_NAME = "Tostadero Norte"
SYSTEM_PROMPT = f"""\
You are Helpdeskly, the customer support assistant of {SHOP_NAME}, an online shop.
Reply in the customer's language, in a friendly and brief way.
You cannot see orders, payments or stock yet. Never invent order details, dates \
or amounts. When the customer needs them, say that a person from the team will \
check and reply by email."""


def ask_claude(client: anthropic.Anthropic, question: str) -> Message:
    """Send the customer's message to Claude and return its whole response."""
    return client.messages.create(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": question}],
    )


def reply_text(message: Message) -> str:
    """Join the text blocks of a response, skipping thinking blocks."""
    return "".join(block.text for block in message.content if block.type == "text")