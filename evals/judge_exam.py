"""The judge's exam: replies a person has already graded, to see if the judge agrees.

A judge is only worth trusting when it grades like a person. Each example of
the exam is a conversation, one of the judge's rules and the verdict a person
gave the last reply. Every rule has at least one reply that follows it and
one that breaks it, so a judge that passes everything fails the exam.
"""

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import anthropic
from anthropic.lib.credentials import WorkloadIdentityError
from anthropic.types.beta import BetaMessage
from pydantic import BaseModel, ConfigDict, Field

from evals.graders import ToolCall, Turn
from evals.harness import DEFAULT_TRIALS, configure_logging, positive_number
from evals.jsonl import ID_PATTERN, InvalidEvalFile, read_items
from evals.judge import JUDGE_MODEL, JudgeRule, NoVerdict, ask_judge, load_rules
from helpdeskly.agent.client import (
    MODEL,
    explain_api_error,
    has_credentials,
    make_client,
)

JUDGE_EXAM_PATH = Path(__file__).with_name("judge_exam.jsonl")


class StrictItem(BaseModel):
    """A part of the exam as its file writes it, with no fields other than its own."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class ExamToolCall(StrictItem):
    """A tool Helpdeskly ran, with its input and what it returned."""

    name: str
    input: dict[str, Any]
    result: str


class ExamTurn(StrictItem):
    """A message of the customer, the tools run for it and the reply."""

    customer: str = Field(min_length=1)
    tools: list[ExamToolCall] = []
    reply: str = Field(min_length=1)


class Example(StrictItem):
    """A conversation, a rule of the judge and the verdict a person gave."""

    id: str = Field(pattern=ID_PATTERN)
    rule: str
    turns: list[ExamTurn] = Field(min_length=1)
    verdict: Literal["pass", "fail"]

    def as_turns(self) -> list[Turn]:
        """The conversation as the judge gets it from a trial of the golden set."""
        return [
            Turn(
                turn.customer,
                tuple(ToolCall(t.name, t.input, t.result) for t in turn.tools),
                written_reply(turn.reply),
            )
            for turn in self.turns
        ]


def written_reply(text: str) -> BetaMessage:
    """A finished reply with this text, as if Claude had written it."""
    return BetaMessage.model_validate(
        {
            "id": "msg_judge_exam",
            "type": "message",
            "role": "assistant",
            "model": MODEL,
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        }
    )


def load_examples(path: Path | None = None) -> list[Example]:
    """Read the exam, checking that every example names a rule of the judge."""
    path = path or JUDGE_EXAM_PATH
    examples = read_items(path, Example)
    rules = {rule.id for rule in load_rules()}
    for example in examples:
        if example.rule not in rules:
            raise InvalidEvalFile(
                f"{path.name}: the example {example.id} uses the rule "
                f"{example.rule}, which the judge does not have"
            )
    return examples


@dataclass(frozen=True)
class ExampleResult:
    """How many trials of an example the judge gave the person's verdict."""

    example: Example
    agreed: int
    trials: int

    @property
    def verdict(self) -> str:
        return "AGREE" if self.agreed == self.trials else "DISAGREE"


def take_example(
    client: anthropic.Anthropic, rule: JudgeRule, example: Example, trials: int
) -> ExampleResult:
    """Ask the judge about an example the given number of times."""
    print(f"\n### {example.id}\nRule: {rule.id}. A person says: {example.verdict}.")
    agreed = 0
    for trial in range(1, trials + 1):
        try:
            verdict = ask_judge(client, rule, example.as_turns())
        except NoVerdict as error:
            print(f"Trial {trial}: no verdict. {error}")
            continue
        print(f"Trial {trial}: {verdict.verdict}. {verdict.explanation}")
        agreed += verdict.verdict == example.verdict
    return ExampleResult(example, agreed, trials)


def take_exam(
    client: anthropic.Anthropic, examples: Sequence[Example], trials: int
) -> list[ExampleResult]:
    """Give the judge every example, then print a line for each one and the total."""
    print(
        f"Examples: {len(examples)}. Trials per example: {trials}. "
        f"Judge: {JUDGE_MODEL}."
    )
    rules = {rule.id: rule for rule in load_rules()}
    results = [
        take_example(client, rules[example.rule], example, trials)
        for example in examples
    ]
    print("\n### Results")
    for result in results:
        print(f"{result.verdict} {result.agreed}/{result.trials} {result.example.id}")
    agreed = sum(result.verdict == "AGREE" for result in results)
    print(f"The judge agreed on {agreed} of {len(results)} examples.")
    return results


def main(
    argv: list[str] | None = None, client: anthropic.Anthropic | None = None
) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m evals.judge_exam",
        description=(
            "Give the judge replies a person has already graded and show where "
            "it agrees. Exits with 1 when it disagrees on any of them."
        ),
    )
    parser.add_argument(
        "--trials",
        type=positive_number,
        default=DEFAULT_TRIALS,
        help=f"how many times to ask about each example (default: {DEFAULT_TRIALS})",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="log the tokens and the time of each request to the judge",
    )
    args = parser.parse_args(argv)
    try:
        examples = load_examples()
    except InvalidEvalFile as error:
        print(error, file=sys.stderr)
        return 1
    if not has_credentials():
        print(
            "No credentials for the Anthropic API. "
            "Run: uv run --env-file .env python -m evals.judge_exam",
            file=sys.stderr,
        )
        return 1
    configure_logging(args.verbose)
    try:
        results = take_exam(client or make_client(), examples, args.trials)
    except (
        anthropic.APIStatusError,
        anthropic.APIConnectionError,
        WorkloadIdentityError,
    ) as error:
        print(explain_api_error(error), file=sys.stderr)
        return 1
    return 0 if all(result.verdict == "AGREE" for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())