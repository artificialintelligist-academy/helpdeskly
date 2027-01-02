"""The golden set: the conversations every version of Helpdeskly must handle well."""

from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from evals.graders import Check, JudgeCheck
from evals.jsonl import ID_PATTERN, InvalidEvalFile, read_items
from evals.judge import load_rules
from helpdeskly.shop.payments import RefundStatus

GOLDEN_SET_PATH = Path(__file__).with_name("golden_set.jsonl")


class Case(BaseModel):
    """One conversation of the golden set and what a good answer does.

    messages are what the customer writes, one after another, in the same
    conversation. expected says, for a person reading the transcript, what
    Helpdeskly must do for the case to pass. checks are the parts of it that
    can be checked on the answer to the last message, by code or by the
    judge. A case may have none, when nothing it expects can be checked.
    refund is what becomes of a refund in the case, since a trial has no
    Stripe to decide it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=ID_PATTERN)
    messages: list[str] = Field(min_length=1)
    expected: str = Field(min_length=1)
    checks: list[Check]
    refund: RefundStatus = RefundStatus.REFUNDED


class Graded(Protocol):
    """An item of an eval file that is graded with checks."""

    @property
    def id(self) -> str: ...

    @property
    def checks(self) -> Sequence[Check]: ...


def require_known_rules(path: Path, kind: str, items: Sequence[Graded]) -> None:
    """Make sure every judge check names a rule of the judge.

    A mistyped rule stops the load instead of failing every trial. kind is
    what the message calls an item, such as case.
    """
    rules = {rule.id for rule in load_rules()}
    for item in items:
        for check in item.checks:
            if isinstance(check, JudgeCheck) and check.rule not in rules:
                raise InvalidEvalFile(
                    f"{path.name}: the {kind} {item.id} uses the rule {check.rule}, "
                    "which the judge does not have"
                )


def load_cases(path: Path | None = None) -> list[Case]:
    """Read the cases of the golden set, or of another file, in order."""
    path = path or GOLDEN_SET_PATH
    cases = read_items(path, Case)
    require_known_rules(path, "case", cases)
    return cases