"""Run the golden set against Claude and show every conversation, to be read by a person."""

import argparse
import json
import logging
import os
import sys
import tempfile
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

import anthropic
from anthropic.types.beta import BetaMessageParam

from evals.golden_set import Case, InvalidGoldenSet, load_cases
from helpdeskly import storage
from helpdeskly.agent import ask_claude, explain_unfinished_reply, reply_with_sources
from helpdeskly.client import API_KEY_VARIABLE, MODEL, explain_api_error, make_client
from helpdeskly.seed import add_test_orders

DEFAULT_TRIALS = 3


def run_trial(client: anthropic.Anthropic, case: Case) -> None:
    """Hold the conversation of a case once and print its transcript.

    Every trial starts from its own new database with the test orders, so
    nothing a trial does can change the next one. Each message of the
    customer is followed by the tools Claude ran for it and the reply. A
    reply that is not complete ends the trial, saying why.
    """
    with (
        tempfile.TemporaryDirectory() as folder,
        closing(storage.connect(Path(folder) / "helpdeskly.db")) as conn,
    ):
        add_test_orders(conn)
        messages: list[BetaMessageParam] = []
        for question in case.messages:
            print(f"Customer: {question}")
            start = len(messages)
            message = ask_claude(client, conn, messages, question)
            for line in tool_calls(messages[start:]):
                print(f"  {line}")
            if message.stop_reason != "end_turn":
                print(f"Unfinished: {explain_unfinished_reply(message)}")
                return
            print(f"Helpdeskly: {reply_with_sources(message)}")


def tool_calls(messages: Sequence[BetaMessageParam]) -> list[str]:
    """Describe the tools Claude ran in these messages, with the input it gave."""
    return [
        f"Tool {block.name} {json.dumps(block.input, ensure_ascii=False)}"
        for message in messages
        if message["role"] == "assistant"
        for block in message["content"]
        if not isinstance(block, dict) and block.type == "tool_use"
    ]


def run_golden_set(
    client: anthropic.Anthropic, cases: Sequence[Case], trials: int
) -> None:
    """Run every case the given number of times, printing each transcript."""
    print(f"Cases: {len(cases)}. Trials per case: {trials}. Model: {MODEL}.")
    for case in cases:
        print(f"\n### {case.id}\nExpected: {case.expected}")
        for trial in range(1, trials + 1):
            print(f"\n--- Trial {trial} of {trials} ---")
            run_trial(client, case)


def selected_cases(cases: list[Case], ids: Sequence[str]) -> list[Case]:
    """The cases with these ids, in the order of the golden set, or all of them."""
    if not ids:
        return cases
    return [case for case in cases if case.id in ids]


def positive_number(text: str) -> int:
    """Read a whole number of 1 or more from the command line."""
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be 1 or more, not {number}")
    return number


def configure_logging(verbose: bool) -> None:
    """Send Helpdeskly's log to the error output, each request only when verbose."""
    logging.basicConfig(format="%(message)s")
    logging.getLogger("helpdeskly").setLevel(
        logging.INFO if verbose else logging.WARNING
    )


def main(
    argv: list[str] | None = None, client: anthropic.Anthropic | None = None
) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m evals",
        description=(
            "Run Helpdeskly's golden set against Claude and print every "
            "conversation, to be read by a person."
        ),
    )
    parser.add_argument(
        "--trials",
        type=positive_number,
        default=DEFAULT_TRIALS,
        help=f"how many times to run each case (default: {DEFAULT_TRIALS})",
    )
    parser.add_argument(
        "--case",
        action="append",
        default=[],
        metavar="ID",
        help="run only this case. Repeat it to run more cases",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="log the tokens and the time of each request to Claude",
    )
    args = parser.parse_args(argv)
    try:
        cases = load_cases()
    except InvalidGoldenSet as error:
        print(error, file=sys.stderr)
        return 1
    unknown = sorted(set(args.case) - {case.id for case in cases})
    if unknown:
        parser.error(f"no case has the id {', '.join(unknown)}")
    if not os.environ.get(API_KEY_VARIABLE, ""):
        print(
            f"{API_KEY_VARIABLE}: missing. Run: uv run --env-file .env python -m evals",
            file=sys.stderr,
        )
        return 1
    configure_logging(args.verbose)
    try:
        run_golden_set(
            client or make_client(), selected_cases(cases, args.case), args.trials
        )
    except (anthropic.APIStatusError, anthropic.APIConnectionError) as error:
        print(explain_api_error(error), file=sys.stderr)
        return 1
    return 0