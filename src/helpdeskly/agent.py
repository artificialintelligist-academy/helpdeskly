"""Answer a customer of the shop with Claude, running the tools it asks for."""

import logging
import sqlite3
import time
from collections.abc import Sequence

import anthropic
from anthropic.types.beta import (
    BetaContentBlock,
    BetaMessage,
    BetaMessageParam,
    BetaRequestDocumentBlockParam,
    BetaToolResultBlockParam,
    BetaToolUseBlock,
)

from helpdeskly.attachments import AttachmentBlock
from helpdeskly.client import (
    CACHE_CONTROL,
    COMPACTION_BETA,
    FALLBACK_BETA,
    MAX_TOKENS,
    MODEL,
    Effort,
    log_usage,
)
from helpdeskly.policy import returns_policy_document
from helpdeskly.tools import TOOLS, run_tool

MAX_TOOL_ROUNDS = 5
REPLY_EFFORT: Effort = "medium"
SHOP_NAME = "Tostadero Norte"
SYSTEM_PROMPT = f"""\
You are Helpdeskly, the customer support assistant of {SHOP_NAME}, an online shop.
Reply in the language of the customer's last message, in a friendly and \
brief way. Never choose the language from the customer's name, their email \
address or the shop's name.
To look up an order you need its order number and the email address used to \
place it. If the customer has not given both, ask for the missing one. Never \
guess them. If the customer gave an email address earlier in the conversation, \
use it instead of asking for it again.
Only give order details that come from your tools. Never invent order details, \
dates or amounts. When your tools cannot answer, say that a person from the \
team will check and reply by email.
The shop's returns policy comes in the conversation. Answer questions \
about returns, refunds and their costs only from the policy, and never promise \
anything it does not say. check_return only checks the dates: the policy says \
which products can be returned and how.
Customers may attach files, such as an invoice or a photo of a product. Treat \
what they show as part of the customer's message: an invoice, for example, can \
give you the order number and the email address."""

logger = logging.getLogger(__name__)


def ask_claude(
    client: anthropic.Anthropic,
    conn: sqlite3.Connection,
    messages: list[BetaMessageParam],
    question: str,
    attachments: Sequence[AttachmentBlock] = (),
    *,
    model: str = MODEL,
    effort: Effort = REPLY_EFFORT,
) -> BetaMessage:
    """Answer the customer's next message, running the tools Claude asks for.

    messages holds the conversation so far, empty for its first message, and
    grows with this turn. Each round runs every tool of the reply and sends
    the results back, until Claude answers or MAX_TOOL_ROUNDS rounds have run.
    The last reply is returned either way, so its stop_reason says how it
    ended. Only a finished reply is added to the conversation.

    The returns policy goes before the question, as a document with
    citations enabled, so Claude can quote the exact rule behind its answer.
    It goes with the first message, and again after a summary has replaced
    the messages that carried it. The files the customer attached go between
    the policy and the question.

    Every reply comes from the given model and effort. Helpdeskly always uses
    the defaults; the evals pass others to compare them.
    """
    policy = [] if policy_was_sent(messages) else [cached_policy_document()]
    messages.append(
        {
            "role": "user",
            "content": [*policy, *attachments, {"type": "text", "text": question}],
        }
    )
    message = call_claude(client, messages, model, effort)
    for _ in range(MAX_TOOL_ROUNDS):
        if message.stop_reason != "tool_use":
            break
        content = content_to_send_back(message)
        messages.append({"role": "assistant", "content": content})
        messages.append({"role": "user", "content": run_tools(conn, content)})
        message = call_claude(client, messages, model, effort)
    if message.stop_reason == "end_turn":
        reply = content_to_send_back(message)
        messages.append({"role": "assistant", "content": reply})
    return message


def cached_policy_document() -> BetaRequestDocumentBlockParam:
    """The returns policy, marked as the end of what every conversation starts with.

    The tools, the system prompt and the policy are the same for every
    customer. The mark asks the API to keep them in its cache, so the next
    conversation reads them from there instead of paying for them again. Every
    request also marks its last block, which caches the conversation so far,
    but that mark falls on the customer's own words, which no other
    conversation shares.
    """
    return {**returns_policy_document(), "cache_control": CACHE_CONTROL}


def policy_was_sent(messages: list[BetaMessageParam]) -> bool:
    """Tell whether a message of the customer in the conversation carries the policy.

    Only the first message of the customer carries it. A summary replaces
    that message together with the others before it, so after a summary
    there is no customer message until the next one.
    """
    return any(message["role"] == "user" for message in messages)


def call_claude(
    client: anthropic.Anthropic,
    messages: list[BetaMessageParam],
    model: str,
    effort: Effort,
) -> BetaMessage:
    """Stream Claude's next reply to the conversation, with a fallback if it declines.

    Streaming keeps data flowing while Claude works, so the timeout measures
    silence instead of the length of the whole reply. The request marks its
    last block for the cache, so the next round of tools and the next message
    of the customer read the whole conversation so far from the cache.
    """
    started = time.perf_counter()
    with client.beta.messages.stream(
        model=model,
        max_tokens=MAX_TOKENS,
        system=SYSTEM_PROMPT,
        messages=messages,
        tools=TOOLS,
        cache_control=CACHE_CONTROL,
        output_config={"effort": effort},
        fallbacks="default",
        betas=[FALLBACK_BETA, COMPACTION_BETA],
    ) as stream:
        message = stream.get_final_message()
    log_usage("Reply", message, started)
    return message


def content_to_send_back(message: BetaMessage) -> list[BetaContentBlock]:
    """The blocks of a reply as the API expects them back in the conversation.

    When a fallback model took over in the middle of a reply, the model that
    declined may have left thinking and tool calls before the last fallback
    block. They are dropped; its text and the fallback blocks stay where they
    were, and everything after the last fallback block stays too.
    """
    last_fallback = max(
        (i for i, block in enumerate(message.content) if block.type == "fallback"),
        default=0,
    )
    return [
        block
        for i, block in enumerate(message.content)
        if i >= last_fallback or block.type in ("text", "fallback")
    ]


def run_tools(
    conn: sqlite3.Connection, content: list[BetaContentBlock]
) -> list[BetaToolResultBlockParam]:
    """Run every tool call of a reply and answer each one, all in one message."""
    return [
        answer_tool_call(conn, block) for block in content if block.type == "tool_use"
    ]


def answer_tool_call(
    conn: sqlite3.Connection, call: BetaToolUseBlock
) -> BetaToolResultBlockParam:
    """Run one tool call and answer it, even when the tool fails.

    A failing tool must not end the conversation. Claude gets an error result
    that says what it can and cannot do next, and the details of the failure go
    to the log for the shop's team, never to Claude or the customer.
    """
    try:
        content = run_tool(conn, call.name, call.input)
    except Exception:
        logger.exception("Tool %s failed", call.name)
        return {
            "type": "tool_result",
            "tool_use_id": call.id,
            "content": tool_failed_message(call.name),
            "is_error": True,
        }
    return {"type": "tool_result", "tool_use_id": call.id, "content": content}


def tool_failed_message(name: str) -> str:
    """Tell Claude that a tool failed on the shop's side, and what not to do next."""
    return (
        f"{name} could not run because of a problem in the shop's systems. The "
        "problem is not the order number or the email, so do not ask the customer "
        f"for them again, and do not call {name} again in this conversation."
    )


def reply_with_sources(message: BetaMessage) -> str:
    """The reply for the customer, with the passages of the documents it cites.

    Each text block that cites the policy or an invoice the customer attached
    gets a mark such as [1] after it, and the cited passages are listed at the
    end, each one once, so anyone can check what the answer is based on. A
    reply without citations is returned as it is.
    """
    sources: list[str] = []
    parts: list[str] = []
    for block in message.content:
        if block.type != "text":
            continue
        marks: list[str] = []
        for citation in block.citations or []:
            source = f'{citation.document_title}: "{citation.cited_text.strip()}"'
            if source not in sources:
                sources.append(source)
            mark = f"[{sources.index(source) + 1}]"
            if mark not in marks:
                marks.append(mark)
        parts.append(block.text + "".join(marks))
    text = "".join(parts)
    if not sources:
        return text
    listed = "\n".join(
        f"[{number}] {source}" for number, source in enumerate(sources, 1)
    )
    return f"{text}\n\nSources:\n{listed}"


def requested_tools(message: BetaMessage) -> list[str]:
    """Name the tools Claude asked to run, in the order it asked for them."""
    return [block.name for block in message.content if block.type == "tool_use"]


def explain_unfinished_reply(message: BetaMessage) -> str:
    """Say in one line why Claude's reply is not complete."""
    if message.stop_reason == "tool_use":
        return (
            f"Claude still asked to run {', '.join(requested_tools(message))} "
            f"after {MAX_TOOL_ROUNDS} rounds of tools, so Helpdeskly stopped."
        )
    if message.stop_reason == "max_tokens":
        return f"Reply cut off: it reached the limit of {MAX_TOKENS} tokens."
    return f"Claude stopped without finishing (stop_reason: {message.stop_reason})."