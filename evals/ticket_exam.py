"""The ticket exam: conversations whose ticket a person has already filled in.

Filing a ticket is one request with nothing to run in between, and nobody
waits for the exam's answer, so the whole exam goes to the API as one
Message Batch, which costs half. The batch returns every ticket at once,
usually within the hour, and the code compares each one with the person's.
"""

import argparse
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import anthropic
from anthropic.lib.credentials import WorkloadIdentityError
from anthropic.types.beta.messages import (
    BetaMessageBatch,
    BetaMessageBatchIndividualResponse,
)
from anthropic.types.beta.messages.batch_create_params import Request
from pydantic import BaseModel, ConfigDict, Field

from evals.harness import DEFAULT_TRIALS, positive_number
from evals.jsonl import ID_PATTERN, InvalidEvalFile, read_items
from helpdeskly.client import explain_api_error, has_credentials, make_client
from helpdeskly.pricing import PRICES, cost_of, dollars
from helpdeskly.ticket_writer import (
    TICKET_MODEL,
    TicketNotFiled,
    Turn,
    read_ticket,
    ticket_request,
)
from helpdeskly.tickets import Category, Ticket

TICKET_EXAM_PATH = Path(__file__).with_name("ticket_exam.jsonl")
POLL_SECONDS = 30


class ExpectedTicket(BaseModel):
    """The fields of the ticket a person filled in, except the summary.

    The summary is free text that can be worded in many ways, so the exam
    leaves it out instead of comparing it word by word.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    category: Category
    order_numbers: list[int]
    language: str = Field(pattern=r"^[a-z]{2}$")
    needs_person: bool


class TicketCase(BaseModel):
    """A conversation and the ticket a person filled in for it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=ID_PATTERN)
    turns: list[Turn] = Field(min_length=1)
    expected: ExpectedTicket


def load_cases(path: Path | None = None) -> list[TicketCase]:
    """Read the cases of the ticket exam, or of another file, in order."""
    return read_items(path or TICKET_EXAM_PATH, TicketCase)


def differences(expected: ExpectedTicket, ticket: Ticket) -> list[str]:
    """Each field of the ticket that is not what the person wrote, and why.

    The order numbers are compared in any order, but each one only once.
    """
    found = []
    if ticket.category != expected.category:
        found.append(f"category: {ticket.category}, expected {expected.category}")
    if sorted(ticket.order_numbers) != sorted(expected.order_numbers):
        found.append(
            f"order_numbers: {ticket.order_numbers}, "
            f"expected {expected.order_numbers}"
        )
    if ticket.language != expected.language:
        found.append(f"language: {ticket.language}, expected {expected.language}")
    if ticket.needs_person != expected.needs_person:
        found.append(
            f"needs_person: {ticket.needs_person}, expected {expected.needs_person}"
        )
    return found


def custom_id(case: TicketCase, trial: int) -> str:
    """The id that ties a request of the batch, and its result, to a trial."""
    return f"{case.id}-trial-{trial}"


def batch_requests(
    cases: Sequence[TicketCase], trials: int, model: str
) -> list[Request]:
    """One request for each trial of each case, the same request Helpdeskly sends.

    Batches do not take a fallback model, which Helpdeskly adds when it
    files a ticket, so a ticket Claude declines fails its trial.
    """
    return [
        {
            "custom_id": custom_id(case, trial),
            "params": ticket_request(case.turns, model),
        }
        for case in cases
        for trial in range(1, trials + 1)
    ]


def wait_for_batch(
    client: anthropic.Anthropic,
    batch: BetaMessageBatch,
    sleep: Callable[[float], object],
) -> BetaMessageBatch:
    """Ask about the batch every POLL_SECONDS until it ends, saying how it goes."""
    progress = ""
    while batch.processing_status != "ended":
        counts = batch.request_counts
        total = sum(
            (
                counts.processing,
                counts.succeeded,
                counts.errored,
                counts.canceled,
                counts.expired,
            )
        )
        now = f"Processed {total - counts.processing} of {total} requests."
        if now != progress:
            print(now)
            progress = now
        sleep(POLL_SECONDS)
        batch = client.beta.messages.batches.retrieve(batch.id)
    return batch


@dataclass(frozen=True)
class TrialResult:
    """Whether the ticket of a trial matched the person's, and what it cost."""

    failures: list[str]
    cost: Decimal
    unpriced: frozenset[str]


def grade_result(
    case: TicketCase, response: BetaMessageBatchIndividualResponse | None
) -> TrialResult:
    """Compare the ticket of one result of the batch with the person's."""
    if response is None:
        return TrialResult(["the batch returned no result"], Decimal(0), frozenset())
    result = response.result
    if result.type == "errored":
        error = result.error.error
        return TrialResult(
            [f"the request failed ({error.type}): {error.message}"],
            Decimal(0),
            frozenset(),
        )
    if result.type != "succeeded":
        return TrialResult([f"the request was {result.type}"], Decimal(0), frozenset())
    cost = cost_of(result.message)
    try:
        failures = differences(case.expected, read_ticket(result.message))
    except TicketNotFiled as error:
        failures = [str(error)]
    return TrialResult(failures, cost.dollars, cost.unpriced)


@dataclass(frozen=True)
class CaseResult:
    """The results of every trial of a case."""

    case: TicketCase
    trials: list[TrialResult]

    @property
    def passed(self) -> int:
        return sum(not trial.failures for trial in self.trials)

    @property
    def verdict(self) -> str:
        """A case passes only when every trial passes, as in the golden set."""
        return "PASS" if self.passed == len(self.trials) else "FAIL"


def grade_case(
    case: TicketCase,
    trials: int,
    responses: dict[str, BetaMessageBatchIndividualResponse],
) -> CaseResult:
    """Grade the ticket of every trial of a case, printing why each one failed."""
    print(f"\n### {case.id}")
    results = []
    for trial in range(1, trials + 1):
        result = grade_result(case, responses.get(custom_id(case, trial)))
        print(f"Trial {trial}: {'FAIL' if result.failures else 'PASS'}")
        for failure in result.failures:
            print(f"  - {failure}")
        results.append(result)
    return CaseResult(case, results)


def take_exam(
    client: anthropic.Anthropic,
    cases: Sequence[TicketCase],
    trials: int,
    model: str,
    sleep: Callable[[float], object],
) -> list[CaseResult]:
    """Send the exam as one batch, wait for it and grade every ticket.

    Results come back in any order, so each one is matched to its trial by
    its custom_id. If the wait is interrupted, the batch is cancelled, so
    the requests it has not run yet are not charged.
    """
    print(f"Cases: {len(cases)}. Trials per case: {trials}. Model: {model}.")
    batch = client.beta.messages.batches.create(
        requests=batch_requests(cases, trials, model)
    )
    print(f"Sent batch {batch.id}. Results usually arrive within the hour.")
    try:
        batch = wait_for_batch(client, batch, sleep)
    except KeyboardInterrupt:
        client.beta.messages.batches.cancel(batch.id)
        print(f"Cancelled batch {batch.id}.")
        raise
    responses = {
        response.custom_id: response
        for response in client.beta.messages.batches.results(batch.id)
    }
    results = [grade_case(case, trials, responses) for case in cases]
    print("\n### Results")
    for result in results:
        print(f"{result.verdict} {result.passed}/{trials} {result.case.id}")
    passed = sum(result.verdict == "PASS" for result in results)
    print(f"Passed {passed} of {len(results)} cases.")
    tickets = [trial for result in results for trial in result.trials]
    cost = sum((ticket.cost for ticket in tickets), Decimal(0))
    print(f"The batch cost {dollars(cost)}, {dollars(cost / len(tickets))} per ticket.")
    unpriced = sorted(set().union(*(ticket.unpriced for ticket in tickets)))
    if unpriced:
        print(
            f"No price for {', '.join(unpriced)} in helpdeskly/pricing.py: "
            "the cost leaves out its requests."
        )
    return results


def main(
    argv: list[str] | None = None,
    client: anthropic.Anthropic | None = None,
    sleep: Callable[[float], object] = time.sleep,
) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m evals.ticket_exam",
        description=(
            "Ask Claude for the ticket of conversations a person has already "
            "filed, in one Message Batch, and compare them field by field. "
            "Exits with 1 when a case fails."
        ),
    )
    parser.add_argument(
        "--model",
        choices=sorted(PRICES),
        default=TICKET_MODEL,
        help=f"the model that fills in the tickets (default: {TICKET_MODEL})",
    )
    parser.add_argument(
        "--trials",
        type=positive_number,
        default=DEFAULT_TRIALS,
        help=f"how many times to ask for each ticket (default: {DEFAULT_TRIALS})",
    )
    parser.add_argument(
        "--case",
        action="append",
        default=[],
        metavar="ID",
        help="ask only for this case. Repeat it to ask for more cases",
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
    if args.case:
        cases = [case for case in cases if case.id in args.case]
    if not has_credentials():
        print(
            "No credentials for the Anthropic API. "
            "Run: uv run --env-file .env python -m evals.ticket_exam",
            file=sys.stderr,
        )
        return 1
    try:
        results = take_exam(
            client or make_client(), cases, args.trials, args.model, sleep
        )
    except (
        anthropic.APIStatusError,
        anthropic.APIConnectionError,
        WorkloadIdentityError,
    ) as error:
        print(explain_api_error(error), file=sys.stderr)
        return 1
    return 0 if all(result.verdict == "PASS" for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())