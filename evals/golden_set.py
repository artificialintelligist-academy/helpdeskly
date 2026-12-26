"""The golden set: the conversations every version of Helpdeskly must handle well."""

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from evals.graders import Check, JudgeCheck
from evals.jsonl import ID_PATTERN, InvalidEvalFile, read_items
from evals.judge import load_rules
from helpdeskly.payments import RefundStatus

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


def load_cases(path: Path | None = None) -> list[Case]:
    """Read the cases of the golden set, or of another file, in order.

    Every judge check must name a rule of the judge, so a mistyped rule stops
    the load instead of failing every trial.
    """
    path = path or GOLDEN_SET_PATH
    cases = read_items(path, Case)
    rules = {rule.id for rule in load_rules()}
    for case in cases:
        for check in case.checks:
            if isinstance(check, JudgeCheck) and check.rule not in rules:
                raise InvalidEvalFile(
                    f"{path.name}: the case {case.id} uses the rule {check.rule}, "
                    "which the judge does not have"
                )
    return cases