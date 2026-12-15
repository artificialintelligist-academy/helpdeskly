"""Summarize a conversation that has grown too long, so it can go on."""

import time

import anthropic
from anthropic.types.beta import BetaMessage, BetaMessageParam

from helpdeskly.agent import REPLY_EFFORT, SHOP_NAME, SYSTEM_PROMPT
from helpdeskly.client import (
    CACHE_CONTROL,
    COMPACTION_BETA,
    MAX_TOKENS,
    MODEL,
    log_usage,
)
from helpdeskly.tools import TOOLS

COMPACT_AT_TOKENS = 150_000
COMPACTION_INSTRUCTIONS = f"""\
Summarize this conversation of {SHOP_NAME}'s customer support, so that it can \
go on from your summary alone. Keep every order number and email address the \
customer gave, what the tools found, what the customer was told or promised, \
what is still open, and the language the customer writes in. Do not call any \
tool: answer with the summary only."""


class ConversationNotSummarized(Exception):
    """Claude wrote no summary of the conversation. The message says why."""


def conversation_tokens(message: BetaMessage) -> int:
    """How many tokens the conversation takes, counting the reply Claude just wrote.

    The next request sends that reply too. With prompt caching, input_tokens
    counts only what was not read from or written to the cache, so those are
    added as well.
    """
    usage = message.usage
    return (
        usage.input_tokens
        + (usage.cache_creation_input_tokens or 0)
        + (usage.cache_read_input_tokens or 0)
        + usage.output_tokens
    )


def summarize_conversation(
    client: anthropic.Anthropic, messages: list[BetaMessageParam]
) -> None:
    """Replace the conversation with a summary that Claude writes.

    The request sends the conversation with the same system prompt and tools,
    and Claude answers with one compaction block instead of a reply. The block
    then goes first, in place of every message it summarizes. Images and
    documents do not survive a summary, so the returns policy is sent again
    with the next message of the customer.

    The request starts like the conversation's own requests, with the same
    model and effort, so it reads the conversation from the cache instead of
    paying for all of it again.

    The request is streamed, so the timeout measures silence while Claude
    reads a long conversation. When Claude writes no summary, the
    conversation stays as it was and ConversationNotSummarized says why.
    """
    started = time.perf_counter()
    with client.beta.messages.stream(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=SYSTEM_PROMPT,
        messages=messages,
        tools=TOOLS,
        cache_control=CACHE_CONTROL,
        output_config={"effort": REPLY_EFFORT},
        compaction={"type": "summarize", "instructions": COMPACTION_INSTRUCTIONS},
        betas=[COMPACTION_BETA],
    ) as stream:
        message = stream.get_final_message()
    log_usage("Summary", message, started)
    if message.stop_reason == "max_tokens":
        raise ConversationNotSummarized(
            f"The summary was cut off: it reached the limit of {MAX_TOKENS} tokens."
        )
    if message.stop_reason != "compaction":
        raise ConversationNotSummarized(
            f"Claude did not write a summary (stop_reason: {message.stop_reason})."
        )
    messages[:] = [{"role": "assistant", "content": message.content}]