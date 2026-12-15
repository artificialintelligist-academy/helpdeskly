"""Run the golden set against Claude, show every conversation and grade it."""

import argparse
import logging
import sys
import tempfile
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import anthropic
from anthropic.lib.credentials import WorkloadIdentityError
from anthropic.types.beta import BetaMessageParam

from evals.golden_set import Case, load_cases
from evals.graders import Judge, ToolCall, Turn, grade
from evals.jsonl import InvalidEvalFile
from evals.judge import JUDGE_MODEL, make_judge
from helpdeskly import storage
from helpdeskly.agent import ask_claude, explain_unfinished_reply, reply_with_sources
from helpdeskly.client import MODEL, explain_api_error, has_credentials, make_client
from helpdeskly.seed import add_test_orders

DEFAULT_TRIALS = 3


def run_trial(client: anthropic.Anthropic, case: Case) -> list[Turn]:
    """Hold the conversation of a case once, printing its transcript as it goes.

    Every trial starts from its own new database with the test orders, so
    nothing a trial does can change the next one. Each message of the
    customer is followed by the tools Claude ran for it and the reply. A
    reply that is not complete ends the trial, saying why. It returns the
    turns of the conversation, for the checks to grade.
    """
    turns: list[Turn] = []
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
            turn = Turn(question, tool_calls(messages[start:]), message)
            turns.append(turn)
            for call in turn.tool_calls:
                print(f"  Tool {call}")
            if not turn.finished:
                print(f"Unfinished: {explain_unfinished_reply(message)}")
                break
            print(f"Helpdeskly: {reply_with_sources(message)}")
    return turns


def tool_calls(messages: Sequence[BetaMessageParam]) -> tuple[ToolCall, ...]:
    """The tools Claude ran in these messages, with the input it gave and the result.

    Claude's calls are blocks of its replies, and Helpdeskly answers each one
    with a result in the next message, which names the call it answers.
    """
    results = {
        block["tool_use_id"]: block["content"]
        for message in messages
        if message["role"] == "user"
        for block in message["content"]
        if isinstance(block, dict) and block["type"] == "tool_result"
    }
    return tuple(
        ToolCall(block.name, block.input, results[block.id])
        for message in messages
        if message["role"] == "assistant"
        for block in message["content"]
        if not isinstance(block, dict) and block.type == "tool_use"
    )


@dataclass(frozen=True)
class CaseResult:
    """How many trials of a case passed its checks."""

    case: Case
    passed: int
    trials: int

    @property
    def verdict(self) -> str:
        """A case passes only when every trial passes: a customer needs it every time."""
        return "PASS" if self.passed == self.trials else "FAIL"


def run_case(
    client: anthropic.Anthropic, judge: Judge, case: Case, trials: int
) -> CaseResult:
    """Run a case the given number of times, grading each trial after its transcript."""
    print(f"\n### {case.id}\nExpected: {case.expected}")
    passed = 0
    for trial in range(1, trials + 1):
        print(f"\n--- Trial {trial} of {trials} ---")
        failures = grade(case.checks, run_trial(client, case), judge)
        if failures:
            print("Checks: FAIL")
            for failure in failures:
                print(f"  - {failure}")
        else:
            passed += 1
            print("Checks: PASS" if case.checks else "Checks: none, read it yourself")
    return CaseResult(case, passed, trials)


def run_golden_set(
    client: anthropic.Anthropic, cases: Sequence[Case], trials: int
) -> list[CaseResult]:
    """Run and grade every case, then print a line for each one and the total."""
    print(
        f"Cases: {len(cases)}. Trials per case: {trials}. Model: {MODEL}. "
        f"Judge: {JUDGE_MODEL}."
    )
    judge = make_judge(client)
    results = [run_case(client, judge, case, trials) for case in cases]
    print("\n### Results")
    for result in results:
        note = "" if result.case.checks else " (no checks, only that it finished)"
        print(
            f"{result.verdict} {result.passed}/{result.trials} {result.case.id}{note}"
        )
    passed = sum(result.verdict == "PASS" for result in results)
    print(f"Passed {passed} of {len(results)} cases.")
    return results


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
            "Run Helpdeskly's golden set against Claude, print every "
            "conversation and grade it with code and a judge. Exits with 1 when "
            "a case fails."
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
    except InvalidEvalFile as error:
        print(error, file=sys.stderr)
        return 1
    unknown = sorted(set(args.case) - {case.id for case in cases})
    if unknown:
        parser.error(f"no case has the id {', '.join(unknown)}")
    if not has_credentials():
        print(
            "No credentials for the Anthropic API. "
            "Run: uv run --env-file .env python -m evals",
            file=sys.stderr,
        )
        return 1
    configure_logging(args.verbose)
    try:
        results = run_golden_set(
            client or make_client(), selected_cases(cases, args.case), args.trials
        )
    except (
        anthropic.APIStatusError,
        anthropic.APIConnectionError,
        WorkloadIdentityError,
    ) as error:
        print(explain_api_error(error), file=sys.stderr)
        return 1
    return 0 if all(result.verdict == "PASS" for result in results) else 1