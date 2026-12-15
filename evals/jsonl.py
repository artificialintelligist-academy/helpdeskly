"""Read the eval files: JSON Lines with one item per line, each with its own id."""

from pathlib import Path

from pydantic import BaseModel, ValidationError

ID_PATTERN = r"^[a-z0-9]+(-[a-z0-9]+)*$"


class InvalidEvalFile(Exception):
    """An eval file has a line that is not valid. The message says which one and why."""


def read_items[Item: BaseModel](path: Path, model: type[Item]) -> list[Item]:
    """Read the items of a JSON Lines file, one per line, in order.

    A line that the model does not accept, or whose id is already taken,
    stops the read with the number of that line.
    """
    items: list[Item] = []
    lines = path.read_text(encoding="utf-8").splitlines()
    for number, line in enumerate(lines, 1):
        try:
            item = model.model_validate_json(line)
        except ValidationError as error:
            reasons = "; ".join(
                f"{'.'.join(map(str, problem['loc'])) or 'line'}: {problem['msg']}"
                for problem in error.errors()
            )
            raise InvalidEvalFile(f"{path.name} line {number}: {reasons}") from error
        if any(other.id == item.id for other in items):
            raise InvalidEvalFile(
                f"{path.name} line {number}: the id {item.id} is already taken"
            )
        items.append(item)
    return items