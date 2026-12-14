"""The golden set: the conversations every version of Helpdeskly must handle well."""

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from evals.graders import Check

GOLDEN_SET_PATH = Path(__file__).with_name("golden_set.jsonl")


class Case(BaseModel):
    """One conversation of the golden set and what a good answer does.

    messages are what the customer writes, one after another, in the same
    conversation. expected says, for a person reading the transcript, what
    Helpdeskly must do for the case to pass. checks are the parts of it that
    code can check on the answer to the last message. A case may have none,
    when nothing it expects can be checked by code.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")
    messages: list[str] = Field(min_length=1)
    expected: str = Field(min_length=1)
    checks: list[Check]


class InvalidGoldenSet(Exception):
    """The golden set file has a line that is not a valid case."""


def load_cases(path: Path | None = None) -> list[Case]:
    """Read the cases of a JSON Lines file, one case per line, in order.

    It reads the golden set unless it is given another file. A line that is
    not a valid case, or whose id is already taken, stops the load with the
    number of that line.
    """
    path = path or GOLDEN_SET_PATH
    cases: list[Case] = []
    lines = path.read_text(encoding="utf-8").splitlines()
    for number, line in enumerate(lines, 1):
        try:
            case = Case.model_validate_json(line)
        except ValidationError as error:
            reasons = "; ".join(
                f"{'.'.join(map(str, problem['loc'])) or 'case'}: {problem['msg']}"
                for problem in error.errors()
            )
            raise InvalidGoldenSet(f"{path.name} line {number}: {reasons}") from error
        if any(other.id == case.id for other in cases):
            raise InvalidGoldenSet(
                f"{path.name} line {number}: the id {case.id} is already taken"
            )
        cases.append(case)
    return cases