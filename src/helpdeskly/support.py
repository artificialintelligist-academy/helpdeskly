"""Answer a customer of the shop with Claude, and file a ticket for the conversation."""

import logging
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass

import anthropic
import pydantic
from anthropic.types.beta import (
    BetaCacheControlEphemeralParam,
    BetaContentBlock,
    BetaMessage,
    BetaMessageParam,
    BetaRequestDocumentBlockParam,
    BetaToolResultBlockParam,
    BetaToolUseBlock,
)

from helpdeskly.attachments import AttachmentBlock
from helpdeskly.policy import returns_policy_document
from helpdeskly.tickets import Ticket
from helpdeskly.tools import TOOLS, run_tool

MODEL = "claude-opus-5-5"
MAX_TOKENS = 16000
TIMEOUT_SECONDS = 60
CONNECT_TIMEOUT_SECONDS = 5
MAX_RETRIES = 2
MAX_TOOL_ROUNDS = 5
FALLBACK_BETA = "server-side-fallback-2026-07-01"
COMPACTION_BETA = "compact-2026-09-04"
COMPACT_AT_TOKENS = 150_000
CACHE_CONTROL: BetaCacheControlEphemeralParam = {"type": "ephemeral"}
SHOP_NAME = "Tostadero Norte"
SYSTEM_PROMPT = f"""\
You are Helpdeskly, the customer support assistant of {SHOP_NAME}, an online shop.
Reply in the customer's language, in a friendly and brief way.
To look up an order you need its order number and the email address used to \
place it. If the customer has not given both, ask for the missing one. Never \
guess them.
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
COMPACTION_INSTRUCTIONS = f"""\
Summarize this conversation of {SHOP_NAME}'s customer support, so that it can \
go on from your summary alone. Keep every order number and email address the \
customer gave, what the tools found, what the customer was told or promised, \
what is still open, and the language the customer writes in. Do not call any \
tool: answer with the summary only."""
TICKET_SYSTEM_PROMPT = f"""\
You file a ticket for each conversation of {SHOP_NAME}'s customer support. You \
get each message of the customer and the reply they were sent, in order. Fill \
in the ticket only from what they say: never guess."""
TICKET_FORMAT = {"type": "json_schema", "schema": anthropic.transform_schema(Ticket)}
TICKET_EFFORT = "low"

logger = logging.getLogger(__name__)


class TicketNotFiled(Exception):
    """Claude's answer could not become a ticket. The message says why."""


class ConversationNotSummarized(Exception):
    """Claude wrote no summary of the conversation. The message says why."""


@dataclass(frozen=True)
class Turn:
    """One message of the customer and the reply Helpdeskly printed for it."""

    question: str
    reply: str


def make_client(
    http_client: anthropic.DefaultHttpxClient | None = None,
) -> anthropic.Anthropic:
    """Create a client that retries passing failures and gives up on a silent API."""
    return anthropic.Anthropic(
        timeout=anthropic.Timeout(TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
        max_retries=MAX_RETRIES,
        http_client=http_client,
    )


def ask_claude(
    client: anthropic.Anthropic,
    conn: sqlite3.Connection,
    messages: list[BetaMessageParam],
    question: str,
    attachments: Sequence[AttachmentBlock] = (),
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
    """
    policy = [] if policy_was_sent(messages) else [cached_policy_document()]
    messages.append(
        {
            "role": "user",
            "content": [*policy, *attachments, {"type": "text", "text": question}],
        }
    )
    message = call_claude(client, messages)
    for _ in range(MAX_TOOL_ROUNDS):
        if message.stop_reason != "tool_use":
            break
        content = content_to_send_back(message)
        messages.append({"role": "assistant", "content": content})
        messages.append({"role": "user", "content": run_tools(conn, content)})
        message = call_claude(client, messages)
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
    client: anthropic.Anthropic, messages: list[BetaMessageParam]
) -> BetaMessage:
    """Stream Claude's next reply to the conversation, with a fallback if it declines.

    Streaming keeps data flowing while Claude works, so the timeout measures
    silence instead of the length of the whole reply. The request marks its
    last block for the cache, so the next round of tools and the next message
    of the customer read the whole conversation so far from the cache.
    """
    started = time.perf_counter()
    with client.beta.messages.stream(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=SYSTEM_PROMPT,
        messages=messages,
        tools=TOOLS,
        cache_control=CACHE_CONTROL,
        fallbacks="default",
        betas=[FALLBACK_BETA, COMPACTION_BETA],
    ) as stream:
        message = stream.get_final_message()
    log_usage("Reply", message, started)
    return message


def log_usage(request: str, message: BetaMessage, started: float) -> None:
    """Log the tokens a request to Claude used and how long it took.

    The usage of each response is the only proof that the cache works: the
    tokens read from the cache cost much less than the rest of the input,
    and the tokens written to it cost a little more.

    When a request runs more than one call, such as a summary or a fallback
    model taking over, the API lists each call in usage.iterations and the
    top-level counts leave some of them out. A summary, for example, reports
    zero there, so the calls are added up instead.
    """
    calls = message.usage.iterations or [message.usage]
    logger.info(
        "%s request: %d input tokens, %d read from the cache, %d written to the "
        "cache, %d output tokens, %.1f s",
        request,
        sum(call.input_tokens for call in calls),
        sum(call.cache_read_input_tokens or 0 for call in calls),
        sum(call.cache_creation_input_tokens or 0 for call in calls),
        sum(call.output_tokens for call in calls),
        time.perf_counter() - started,
    )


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

    The request starts like the conversation's own requests, so it reads the
    conversation from the cache instead of paying for all of it again.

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


def write_ticket(client: anthropic.Anthropic, turns: Sequence[Turn]) -> Ticket:
    """Ask Claude to fill in the ticket of a conversation, and check it.

    Claude gets every message of the customer and its reply, in order. They
    come from Helpdeskly's own record of the conversation, never from a
    summary, so the ticket covers the whole conversation.

    The API makes Claude's answer follow the ticket's JSON schema, except when
    Claude declines or runs out of tokens, so the stop reason is checked first.
    Pydantic then checks the answer again, including the rules the SDK moved
    into the field descriptions instead of sending them, such as the language
    code pattern. Any of these problems raises TicketNotFiled.

    The request is not streamed. When a fallback model takes over a request
    that is not streamed, the API leaves out what the declining model had
    written, so the text of the response is the fallback model's whole answer.

    The request does not use the cache. Almost all of it is the conversation,
    which no other ticket shares, so it would be written to the cache and
    never read back.
    """
    conversation = "\n\n".join(
        f"<customer_message>\n{turn.question}\n</customer_message>\n\n"
        f"<reply>\n{turn.reply}\n</reply>"
        for turn in turns
    )
    started = time.perf_counter()
    message = client.beta.messages.create(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=TICKET_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": conversation}],
        output_config={"effort": TICKET_EFFORT, "format": TICKET_FORMAT},
        fallbacks="default",
        betas=[FALLBACK_BETA],
    )
    log_usage("Ticket", message, started)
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


def reply_text(message: BetaMessage) -> str:
    """Join the text blocks of a response, skipping thinking and fallback blocks."""
    return "".join(block.text for block in message.content if block.type == "text")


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


def answered_by_fallback(message: BetaMessage) -> bool:
    """Tell whether a fallback model, not the requested one, wrote the reply."""
    fallback_ran = any(
        iteration.type == "fallback_message"
        for iteration in message.usage.iterations or []
    )
    return fallback_ran and message.stop_reason != "refusal"