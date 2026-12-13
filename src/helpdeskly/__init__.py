"""Helpdeskly: a customer support agent for an online shop."""

import argparse
import os
import sys
from contextlib import closing

import anthropic

from helpdeskly import storage
from helpdeskly.seed import add_test_orders
from helpdeskly.support import (
    MAX_TOKENS,
    MAX_TOOL_ROUNDS,
    TIMEOUT_SECONDS,
    answered_by_fallback,
    ask_claude,
    make_client,
    reply_text,
    requested_tools,
)

API_KEY_VARIABLE = "ANTHROPIC_API_KEY"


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


def ask(question: str, client: anthropic.Anthropic | None) -> int:
    """Answer one customer message and warn when the reply is not complete."""
    if not api_key_is_set():
        return 1
    try:
        with closing(storage.connect()) as conn:
            message = ask_claude(client or make_client(), conn, question)
    except anthropic.APIStatusError as error:
        print(explain_status_error(error), file=sys.stderr)
        return 1
    except anthropic.APIConnectionError as error:
        print(explain_connection_error(error), file=sys.stderr)
        return 1
    text = reply_text(message)
    if text:
        print(text)
    if answered_by_fallback(message):
        print(f"Answered by the fallback model {message.model}.", file=sys.stderr)
    if message.stop_reason == "end_turn":
        return 0
    if message.stop_reason == "tool_use":
        print(
            f"Claude still asked to run {', '.join(requested_tools(message))} "
            f"after {MAX_TOOL_ROUNDS} rounds of tools, so Helpdeskly stopped.",
            file=sys.stderr,
        )
    elif message.stop_reason == "max_tokens":
        print(
            f"Reply cut off: it reached the limit of {MAX_TOKENS} tokens.",
            file=sys.stderr,
        )
    else:
        print(
            f"Claude stopped without finishing (stop_reason: {message.stop_reason}).",
            file=sys.stderr,
        )
    return 1


def main(
    argv: list[str] | None = None, client: anthropic.Anthropic | None = None
) -> int:
    parser = argparse.ArgumentParser(
        prog="helpdeskly",
        description="A customer support agent for an online shop.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", help="check that Helpdeskly is configured")
    ask_command = commands.add_parser("ask", help="answer one customer message")
    ask_command.add_argument("question", help="the customer's message")
    commands.add_parser("seed", help="load the test shop's orders")
    args = parser.parse_args(argv)
    if args.command == "ask":
        return ask(args.question, client)
    if args.command == "seed":
        return seed()
    return doctor()