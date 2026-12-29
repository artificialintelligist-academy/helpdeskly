"""Run the golden set against Claude, show every conversation and grade it."""

import argparse
import asyncio
import logging
import sqlite3
import sys
import tempfile
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from statistics import median

import anthropic
from anthropic.lib.credentials import WorkloadIdentityError
from claude_agent_sdk import ClaudeSDKError

from evals.golden_set import Case, load_cases
from evals.graders import Judge, ToolCall, Turn, grade
from evals.jsonl import InvalidEvalFile
from evals.judge import JUDGE_MODEL, JUDGE_REQUEST, make_judge
from helpdeskly import storage
from helpdeskly.agent import (
    REPLY_EFFORT,
    AgentError,
    Answer,
    Conversation,
    explain_unfinished_reply,
    reply_with_sources,
)
from helpdeskly.client import (
    EFFORTS,
    MODEL,
    Effort,
    explain_api_error,
    has_credentials,
    make_client,
)
from helpdeskly.measures import Stopwatch
from helpdeskly.orders import Order
from helpdeskly.payments import Refund, RefundStatus
from helpdeskly.pricing import PRICES, Bill, dollars, metered
from helpdeskly.seed import add_test_orders
from helpdeskly.tools import AddressChange, tool_name

DEFAULT_TRIALS = 3


@dataclass(frozen=True)
class Settings:
    """The model and effort Helpdeskly answers with in a run of the golden set."""

    model: str = MODEL
    effort: Effort = REPLY_EFFORT


@dataclass(frozen=True)
class Wait:
    """How many seconds a customer waits for the first text of a reply, and for all of it."""

    first_text: float
    total: float


@dataclass(frozen=True)
class Trial:
    """The turns of a conversation, for the checks to grade, and the wait of each reply."""

    turns: list[Turn]
    waits: list[Wait]


def run_trial(case: Case, settings: Settings) -> Trial:
    """Hold the conversation of a case once, printing its transcript as it goes.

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
        return asyncio.run(hold_conversation(conn, case, settings))


class RefundWithoutStripe:
    """Payments that answer every refund as the case says, without calling Stripe.

    The golden set grades how Claude answers, not Stripe, so a trial refunds
    nothing for real and needs no Stripe key. Each refund is printed in the
    transcript.
    """

    def __init__(self, status: RefundStatus) -> None:
        self._status = status

    def refund(self, order: Order) -> Refund:
        print(f"  Refund of order {order.number} without Stripe: {self._status}")
        return Refund(self._status, order.total_cents)


async def hold_conversation(
    conn: sqlite3.Connection, case: Case, settings: Settings
) -> Trial:
    """Send each message of the case in one conversation, printing what happens."""
    trial = Trial([], [])
    async with Conversation(
        conn,
        RefundWithoutStripe(case.refund),
        model=settings.model,
        effort=settings.effort,
        confirm=decline_and_say_so,
    ) as conversation:
        for question in case.messages:
            print(f"Customer: {question}")
            stopwatch = Stopwatch()
            answer = await conversation.ask(question, watch=stopwatch.watch)
            total = stopwatch.total()
            turn = Turn(question, tool_calls(answer), answer.reply)
            trial.turns.append(turn)
            for call in turn.tool_calls:
                print(f"  Tool {call}")
            if not answer.finished:
                print(f"Unfinished: {explain_unfinished_reply(answer)}")
                break
            if stopwatch.to_first_text is not None:
                trial.waits.append(Wait(stopwatch.to_first_text, total))
            print(f"Helpdeskly: {reply_with_sources(answer.reply)}")
    return trial


async def decline_and_say_so(change: AddressChange) -> bool:
    """Answer no when Claude wants to change an order, saying so in the transcript.

    A golden set has nobody to ask, so no trial changes an order: the cases
    check that Claude asks when it should, and only then.
    """
    print(
        f"  Confirm? No: order {change.order_number} keeps going to "
        f"{change.old_address}, not {change.new_address}"
    )
    return False


def tool_calls(answer: Answer) -> tuple[ToolCall, ...]:
    """The tools Claude ran to answer a message, with its input and the result.

    Claude's calls are blocks of its responses, and each one was answered
    with a result that names the call it answers.
    """
    return tuple(
        ToolCall(tool_name(block.name), block.input, answer.tool_results[block.id])
        for response in answer.responses
        for block in response.content
        if block.type == "tool_use"
    )


def helpdeskly_cost(bill: Bill) -> Decimal:
    """What Helpdeskly's own requests on a bill cost, leaving out the judge's."""
    return bill.total() - bill.total(JUDGE_REQUEST)


@dataclass(frozen=True)
class CaseResult:
    """How many trials of a case passed its checks, their bills and their waits."""

    case: Case
    passed: int
    bills: list[Bill]
    waits: list[Wait]

    @property
    def trials(self) -> int:
        return len(self.bills)

    @property
    def verdict(self) -> str:
        """A case passes only when every trial passes: a customer needs it every time."""
        return "PASS" if self.passed == self.trials else "FAIL"

    @property
    def helpdeskly_cost(self) -> Decimal:
        return sum((helpdeskly_cost(bill) for bill in self.bills), Decimal(0))

    @property
    def judge_cost(self) -> Decimal:
        return sum((bill.total(JUDGE_REQUEST) for bill in self.bills), Decimal(0))

    @property
    def unpriced(self) -> set[str]:
        return set().union(*(bill.unpriced for bill in self.bills))


def run_case(
    judge: Judge,
    case: Case,
    trials: int,
    settings: Settings,
) -> CaseResult:
    """Run a case the given number of times, grading each trial after its transcript.

    Each trial has its own bill, which every request of the trial is charged
    to, Helpdeskly's and the judge's, and the trial ends saying what it cost
    and how long the customer would have waited for each reply.
    """
    print(f"\n### {case.id}\nExpected: {case.expected}")
    passed = 0
    bills: list[Bill] = []
    waits: list[Wait] = []
    for number in range(1, trials + 1):
        print(f"\n--- Trial {number} of {trials} ---")
        with metered() as bill:
            trial = run_trial(case, settings)
            failures = grade(case.checks, trial.turns, judge)
        bills.append(bill)
        waits.extend(trial.waits)
        if failures:
            print("Checks: FAIL")
            for failure in failures:
                print(f"  - {failure}")
        else:
            passed += 1
            print("Checks: PASS" if case.checks else "Checks: none, read it yourself")
        print(
            f"Cost: {dollars(helpdeskly_cost(bill))}, "
            f"judge {dollars(bill.total(JUDGE_REQUEST))}"
        )
        for wait in trial.waits:
            print(
                f"First text: {wait.first_text:.1f} s, whole reply {wait.total:.1f} s"
            )
    return CaseResult(case, passed, bills, waits)


def run_golden_set(
    client: anthropic.Anthropic,
    cases: Sequence[Case],
    trials: int,
    settings: Settings,
) -> list[CaseResult]:
    """Run and grade every case, then print a line for each one and the totals.

    Each line says what one trial of the case cost Helpdeskly on average, and
    the totals say what Helpdeskly and the judge cost and how long a reply
    takes, so runs with different models or efforts can be compared on their
    results, their cost and their wait. Half of the replies take the time
    printed or less, because a single slow one would spoil an average.
    """
    print(
        f"Cases: {len(cases)}. Trials per case: {trials}. "
        f"Model: {settings.model}, effort {settings.effort}. Judge: {JUDGE_MODEL}."
    )
    judge = make_judge(client)
    results = [run_case(judge, case, trials, settings) for case in cases]
    print("\n### Results")
    for result in results:
        note = "" if result.case.checks else " (no checks, only that it finished)"
        print(
            f"{result.verdict} {result.passed}/{result.trials} {result.case.id}, "
            f"{dollars(result.helpdeskly_cost / result.trials)} per trial{note}"
        )
    passed = sum(result.verdict == "PASS" for result in results)
    print(f"Passed {passed} of {len(results)} cases.")
    cost = sum((result.helpdeskly_cost for result in results), Decimal(0))
    trials_run = sum(result.trials for result in results)
    judge_cost = sum((result.judge_cost for result in results), Decimal(0))
    print(
        f"Helpdeskly cost {dollars(cost)}, {dollars(cost / trials_run)} per trial. "
        f"The judge cost {dollars(judge_cost)}."
    )
    waits = [wait for result in results for wait in result.waits]
    if waits:
        print(
            f"First text: {median(wait.first_text for wait in waits):.1f} s, "
            f"whole reply {median(wait.total for wait in waits):.1f} s."
        )
    unpriced = sorted(set().union(*(result.unpriced for result in results)))
    if unpriced:
        print(
            f"No price for {', '.join(unpriced)} in helpdeskly/pricing.py: "
            "the cost leaves out its requests."
        )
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
            "conversation, grade it with code and a judge and say what it cost "
            "and how long it took. "
            "Exits with 1 when a case fails."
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
        "--model",
        choices=sorted(PRICES),
        default=MODEL,
        help=f"the model Helpdeskly answers with (default: {MODEL})",
    )
    parser.add_argument(
        "--effort",
        choices=EFFORTS,
        default=REPLY_EFFORT,
        help=f"how much the model thinks before it answers (default: {REPLY_EFFORT})",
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
            client or make_client(),
            selected_cases(cases, args.case),
            args.trials,
            Settings(args.model, args.effort),
        )
    except (
        anthropic.APIStatusError,
        anthropic.APIConnectionError,
        WorkloadIdentityError,
    ) as error:
        print(explain_api_error(error), file=sys.stderr)
        return 1
    except AgentError as error:
        print(error, file=sys.stderr)
        return 1
    except ClaudeSDKError as error:
        print(f"Could not run Claude through the Agent SDK. {error}", file=sys.stderr)
        return 1
    return 0 if all(result.verdict == "PASS" for result in results) else 1