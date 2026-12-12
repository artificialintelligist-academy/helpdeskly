"""Helpdeskly: a customer support agent for an online shop."""

import argparse
import os
import sys

import anthropic

from helpdeskly.support import MAX_TOKENS, ask_claude, reply_text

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


def ask(question: str, client: anthropic.Anthropic | None) -> int:
    """Answer one customer message and warn when the reply is not complete."""
    if not api_key_is_set():
        return 1
    message = ask_claude(client or anthropic.Anthropic(), question)
    text = reply_text(message)
    if text:
        print(text)
    if message.stop_reason == "end_turn":
        return 0
    if message.stop_reason == "max_tokens":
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
    args = parser.parse_args(argv)
    if args.command == "ask":
        return ask(args.question, client)
    return doctor()