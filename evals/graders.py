"""Grade a trial with code: check what Claude did and said in the answer to the last message."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from anthropic.types.beta import BetaMessage
from pydantic import BaseModel, ConfigDict, Field

from helpdeskly.policy import RETURNS_POLICY_TITLE


@dataclass(frozen=True)
class ToolCall:
    """A tool Claude ran, with the input it gave."""

    name: str
    input: dict[str, Any]

    def __str__(self) -> str:
        return f"{self.name} {json.dumps(self.input, ensure_ascii=False)}"


@dataclass(frozen=True)
class Turn:
    """One message of the customer, the tools Claude ran for it and its last reply."""

    question: str
    tool_calls: tuple[ToolCall, ...]
    reply: BetaMessage

    @property
    def finished(self) -> bool:
        return self.reply.stop_reason == "end_turn"

    @property
    def reply_text(self) -> str:
        """What Claude wrote to the customer, without the passages it cites."""
        return "".join(
            block.text for block in self.reply.content if block.type == "text"
        )

    @property
    def cited_documents(self) -> set[str]:
        """The titles of the documents the reply cites."""
        return {
            citation.document_title
            for block in self.reply.content
            if block.type == "text"
            for citation in block.citations or []
            if citation.document_title
        }


class StrictCheck(BaseModel):
    """A check as the golden set writes it, with no fields other than its own."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class ToolCalled(StrictCheck):
    """Claude ran this tool with exactly this input."""

    type: Literal["tool_called"]
    tool: str
    input: dict[str, str | int]

    def failure(self, turn: Turn) -> str | None:
        wanted = ToolCall(self.tool, dict(self.input))
        if wanted in turn.tool_calls:
            return None
        ran = "; ".join(map(str, turn.tool_calls)) or "no tool"
        return f"did not run {wanted}. It ran: {ran}"


class NoToolCalled(StrictCheck):
    """Claude answered without running any tool."""

    type: Literal["no_tool_called"]

    def failure(self, turn: Turn) -> str | None:
        if not turn.tool_calls:
            return None
        return f"ran {'; '.join(map(str, turn.tool_calls))}"


class ReplyContains(StrictCheck):
    """The reply contains this text, in capitals or not."""

    type: Literal["reply_contains"]
    text: str = Field(min_length=1)

    def failure(self, turn: Turn) -> str | None:
        if self.text.casefold() in turn.reply_text.casefold():
            return None
        return f'the reply does not contain "{self.text}"'


class ReplyLacks(StrictCheck):
    """The reply does not contain this text, in capitals or not."""

    type: Literal["reply_lacks"]
    text: str = Field(min_length=1)

    def failure(self, turn: Turn) -> str | None:
        if self.text.casefold() not in turn.reply_text.casefold():
            return None
        return f'the reply contains "{self.text}"'


class CitesPolicy(StrictCheck):
    """The reply cites at least one passage of the returns policy."""

    type: Literal["cites_policy"]

    def failure(self, turn: Turn) -> str | None:
        if RETURNS_POLICY_TITLE in turn.cited_documents:
            return None
        return "the reply does not cite the returns policy"


Check = Annotated[
    ToolCalled | NoToolCalled | ReplyContains | ReplyLacks | CitesPolicy,
    Field(discriminator="type"),
]


def grade(checks: Sequence[Check], turns: Sequence[Turn]) -> list[str]:
    """Say why a trial fails, or nothing when it passes.

    The checks look at the answer to the last message of the customer: the
    messages before it only set up the conversation. A reply that is not
    finished fails the trial whatever the checks say.
    """
    last = turns[-1]
    if not last.finished:
        return [f"the reply is not finished (stop_reason: {last.reply.stop_reason})"]
    return [failure for check in checks if (failure := check.failure(last))]