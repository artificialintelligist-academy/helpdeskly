"""Helpdeskly: a customer support agent for an online shop."""

import argparse
import logging
import os
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

import anthropic
from anthropic.types.beta import BetaMessage, BetaMessageParam

from helpdeskly import storage
from helpdeskly.attachments import (
    AttachmentNotSupported,
    check_attachments,
    uploaded_attachments,
)
from helpdeskly.seed import add_test_orders
from helpdeskly.support import (
    COMPACT_AT_TOKENS,
    MAX_TOKENS,
    MAX_TOOL_ROUNDS,
    TIMEOUT_SECONDS,
    ConversationNotSummarized,
    TicketNotFiled,
    Turn,
    answered_by_fallback,
    ask_claude,
    conversation_tokens,
    make_client,
    reply_text,
    reply_with_sources,
    requested_tools,
    summarize_conversation,
    write_ticket,
)

logger = logging.getLogger(__name__)

API_KEY_VARIABLE = "ANTHROPIC_API_KEY"
EXIT_WORD = "exit"
PROMPT = "> "


def api_key_is_set() -> bool:
    """Tell whether the key is set, explaining how to fix it when it is not."""
    if os.environ.get(API_KEY_VARIABLE, ""):
        return True
    print(f"{API_KEY_VARIABLE}: missing", file=sys.stderr)
    print(
        "Copy .env.example to .env, paste your key there and run: "
        "uv run --env-file .env helpdeskly doctor",
        file=sys.stderr,
    )
    return False


def doctor() -> int:
    """Check the configuration without ever showing a secret."""
    if not api_key_is_set():
        return 1
    api_key = os.environ[API_KEY_VARIABLE]
    print(f"{API_KEY_VARIABLE}: set ({len(api_key)} characters)")
    return 0


def seed() -> int:
    """Load the test shop's orders into an empty database."""
    with closing(storage.connect()) as conn:
        added = add_test_orders(conn)
    if added:
        print(f"Added {added} test orders to {storage.db_path()}.")
    else:
        print(f"{storage.db_path()} already has orders, nothing to add.")
    return 0


UNAVAILABLE_ERROR_TYPES = ("api_error", "overloaded_error", "timeout_error")


def explain_status_error(error: anthropic.APIStatusError) -> str:
    """Say in one line why the API answered with an error and what to do next.

    It branches on the error type, which also names errors that arrive in the
    middle of a streamed reply, when the HTTP status is already 200.
    """
    if error.type == "authentication_error":
        reason = f"The API key was rejected. Check {API_KEY_VARIABLE} in .env."
    elif error.type == "rate_limit_error":
        reason = "Too many requests for this account. Try again in a minute."
    elif error.type in UNAVAILABLE_ERROR_TYPES or error.status_code >= 500:
        reason = (
            f"Claude is not available ({error.type or error.status_code}). "
            "Try again later."
        )
    else:
        reason = f"The API refused the request ({error.type}): {error.api_message}"
    return f"{reason} Request id: {error.request_id}"


def explain_connection_error(error: anthropic.APIConnectionError) -> str:
    """Say in one line why no answer arrived from the API."""
    if isinstance(error, anthropic.APITimeoutError):
        return f"Claude sent nothing for {TIMEOUT_SECONDS} s. Try again later."
    return "Could not reach the Anthropic API. Check your internet connection."


def explain_api_error(
    error: anthropic.APIStatusError | anthropic.APIConnectionError,
) -> str:
    """Say in one line why a call to the API failed."""
    if isinstance(error, anthropic.APIStatusError):
        return explain_status_error(error)
    return explain_connection_error(error)


def ask(
    question: str, attachments: Sequence[Path], client: anthropic.Anthropic | None
) -> int:
    """Answer one customer message and file a ticket for the conversation.

    The files the customer attached are checked before anything is sent.
    They are uploaded for this conversation only and deleted once Claude has
    answered. It warns and files no ticket when the reply is not complete.
    When the ticket cannot be filed, the customer keeps the reply already
    printed and Helpdeskly says why on the error output.
    """
    if not api_key_is_set():
        return 1
    try:
        check_attachments(attachments)
    except AttachmentNotSupported as error:
        print(error, file=sys.stderr)
        return 1
    client = client or make_client()
    with closing(storage.connect()) as conn:
        try:
            with uploaded_attachments(client, attachments) as files:
                message = ask_claude(client, conn, [], question, files)
        except (anthropic.APIStatusError, anthropic.APIConnectionError) as error:
            print(explain_api_error(error), file=sys.stderr)
            return 1
        if not show_reply(message):
            return 1
        return file_ticket(client, conn, [Turn(question, reply_text(message))])


def chat(client: anthropic.Anthropic | None) -> int:
    """Hold a conversation with a customer until they write exit or press Ctrl+D.

    Claude gets the whole conversation with every message. When it has grown
    past COMPACT_AT_TOKENS, Helpdeskly asks Claude to summarize it before it
    answers the next message, so the conversation never outgrows the context
    window. If a reply fails or is not complete, the chat ends with code 1.
    Either way, the turns answered so far get one ticket.
    """
    if not api_key_is_set():
        return 1
    client = client or make_client()
    print(f"Write {EXIT_WORD} or press Ctrl+D to end the chat.", file=sys.stderr)
    messages: list[BetaMessageParam] = []
    turns: list[Turn] = []
    tokens = 0
    exit_code = 0
    with closing(storage.connect()) as conn:
        while (question := read_customer_message()) is not None:
            if tokens > COMPACT_AT_TOKENS:
                summarize(client, messages)
            try:
                message = ask_claude(client, conn, messages, question)
            except (anthropic.APIStatusError, anthropic.APIConnectionError) as error:
                print(explain_api_error(error), file=sys.stderr)
                exit_code = 1
                break
            if not show_reply(message):
                exit_code = 1
                break
            turns.append(Turn(question, reply_text(message)))
            tokens = conversation_tokens(message)
        if not turns:
            return exit_code
        return file_ticket(client, conn, turns) or exit_code


def read_customer_message() -> str | None:
    """Wait for the customer's next message, or None when they end the chat."""
    while True:
        try:
            message = input(PROMPT).strip()
        except EOFError:
            print()
            return None
        if message.lower() == EXIT_WORD:
            return None
        if message:
            return message


def summarize(client: anthropic.Anthropic, messages: list[BetaMessageParam]) -> None:
    """Summarize the conversation, or keep it whole and say why not.

    A summary that fails does not end the chat: the conversation still fits
    the context window, and Helpdeskly tries again after the next message.
    """
    try:
        summarize_conversation(client, messages)
    except (anthropic.APIStatusError, anthropic.APIConnectionError) as error:
        reason = explain_api_error(error)
    except ConversationNotSummarized as error:
        reason = str(error)
    else:
        print(
            f"Summarized the conversation: it had grown past {COMPACT_AT_TOKENS} "
            "tokens.",
            file=sys.stderr,
        )
        return
    print(f"Conversation not summarized. {reason}", file=sys.stderr)


def show_reply(message: BetaMessage) -> bool:
    """Print Claude's reply and tell whether it is complete, warning when it is not."""
    if reply_text(message):
        print(reply_with_sources(message))
    if answered_by_fallback(message):
        print(f"Answered by the fallback model {message.model}.", file=sys.stderr)
    if message.stop_reason != "end_turn":
        print(explain_unfinished_reply(message), file=sys.stderr)
        return False
    return True


def file_ticket(
    client: anthropic.Anthropic, conn: sqlite3.Connection, turns: Sequence[Turn]
) -> int:
    """File one ticket for the conversation and return the exit code.

    When the ticket cannot be filed, Helpdeskly says why on the error output.
    The ticket keeps the customer's messages and the replies, each set
    separated by blank lines.
    """
    try:
        ticket = write_ticket(client, turns)
    except (anthropic.APIStatusError, anthropic.APIConnectionError) as error:
        print(f"No ticket filed. {explain_api_error(error)}", file=sys.stderr)
        return 1
    except TicketNotFiled as error:
        print(f"No ticket filed. {error}", file=sys.stderr)
        return 1
    questions = "\n\n".join(turn.question for turn in turns)
    replies = "\n\n".join(turn.reply for turn in turns)
    storage.add_ticket(conn, questions, replies, ticket)
    return 0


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


def tickets() -> int:
    """Count the tickets filed so far, by category."""
    with closing(storage.connect()) as conn:
        counts = storage.count_tickets(conn)
        needing_person = storage.count_tickets_needing_person(conn)
    print(f"Tickets: {sum(counts.values())}")
    for category, count in counts.items():
        print(f"  {category}: {count}")
    print(f"Need a person: {needing_person}")
    return 0


def configure_logging(verbose: bool) -> None:
    """Send Helpdeskly's log to the error output.

    Problems are always logged. Each request to Claude is logged only when
    verbose is set.
    """
    logging.basicConfig(format="%(message)s")
    logger.setLevel(logging.INFO if verbose else logging.WARNING)


def main(
    argv: list[str] | None = None, client: anthropic.Anthropic | None = None
) -> int:
    parser = argparse.ArgumentParser(
        prog="helpdeskly",
        description="A customer support agent for an online shop.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="log the tokens and the time of each request to Claude",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", help="check that Helpdeskly is configured")
    ask_command = commands.add_parser("ask", help="answer one customer message")
    ask_command.add_argument("question", help="the customer's message")
    ask_command.add_argument(
        "--attach",
        action="append",
        default=[],
        type=Path,
        metavar="FILE",
        help=(
            "a file the customer sent: a PDF or a JPEG, PNG, GIF or WebP image. "
            "Repeat it to attach more files"
        ),
    )
    commands.add_parser("chat", help="hold a conversation with a customer")
    commands.add_parser("seed", help="load the test shop's orders")
    commands.add_parser("tickets", help="count the tickets filed so far")
    args = parser.parse_args(argv)
    configure_logging(args.verbose)
    if args.command == "ask":
        return ask(args.question, args.attach, client)
    if args.command == "chat":
        return chat(client)
    if args.command == "seed":
        return seed()
    if args.command == "tickets":
        return tickets()
    return doctor()