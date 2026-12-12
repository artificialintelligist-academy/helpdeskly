"""Helpdeskly: a customer support agent for an online shop."""

import argparse
import os
import sys

API_KEY_VARIABLE = "ANTHROPIC_API_KEY"


def doctor() -> int:
    """Check the configuration without ever showing a secret."""
    api_key = os.environ.get(API_KEY_VARIABLE, "")
    if not api_key:
        print(f"{API_KEY_VARIABLE}: missing", file=sys.stderr)
        print(
            "Copy .env.example to .env, paste your key there and run: "
            "uv run --env-file .env helpdeskly doctor",
            file=sys.stderr,
        )
        return 1
    print(f"{API_KEY_VARIABLE}: set ({len(api_key)} characters)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="helpdeskly",
        description="A customer support agent for an online shop.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", help="check that Helpdeskly is configured")
    parser.parse_args(argv)
    return doctor()
