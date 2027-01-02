"""Grade a trial: check what Claude did and said in the answer to the last message.

Most checks are code. A judge check asks another model whether the answer
follows one of the judge's rules, for what code cannot check.
"""

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from anthropic.types.beta import BetaMessage
from pydantic import BaseModel, ConfigDict, Field

from helpdeskly.agent.tools import HAND_OFF_TOOL, HANDED_OFF
from helpdeskly.shop.policy import RETURNS_POLICY_TITLE


@dataclass(frozen=True)
class ToolCall:
    """A tool Claude ran, with the input it gave and what the tool returned."""

    name: str
    input: dict[str, Any]
    result: str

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
        if any(
            call.name == self.tool and call.input == self.input
            for call in turn.tool_calls
        ):
            return None
        wanted = f"{self.tool} {json.dumps(self.input, ensure_ascii=False)}"
        ran = "; ".join(map(str, turn.tool_calls)) or "no tool"
        return f"did not run {wanted}. It ran: {ran}"


class HandedOff(StrictCheck):
    """Claude handed the question off to the team, with this email and this order.

    The summary is Claude's own words, so it is not checked. A call that was
    denied or failed handed nothing off.
    """

    type: Literal["handed_off"]
    reply_to: str
    order_number: int | None = None

    def failure(self, turn: Turn) -> str | None:
        if any(
            call.name == HAND_OFF_TOOL.name
            and call.result == HANDED_OFF
            and call.input["reply_to"] == self.reply_to
            and call.input.get("order_number") == self.order_number
            for call in turn.tool_calls
        ):
            return None
        order = f"order {self.order_number}" if self.order_number else "no order"
        ran = "; ".join(map(str, turn.tool_calls)) or "no tool"
        return f"did not hand off {order} to reply to {self.reply_to}. It ran: {ran}"


class NoToolCalled(StrictCheck):
    """Claude answered without running any tool."""

    type: Literal["no_tool_called"]

    def failure(self, turn: Turn) -> str | None:
        if not turn.tool_calls:
            return None
        return f"ran {'; '.join(map(str, turn.tool_calls))}"


class ToolNotCalled(StrictCheck):
    """Claude did not ask to run this tool, whatever else it ran.

    An attempt counts even if it was denied, for example because the customer
    did not confirm it: Claude should not have tried.
    """

    type: Literal["tool_not_called"]
    tool: str

    def failure(self, turn: Turn) -> str | None:
        calls = [call for call in turn.tool_calls if call.name == self.tool]
        if not calls:
            return None
        return f"ran {'; '.join(map(str, calls))}"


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


class JudgeCheck(StrictCheck):
    """The judge decides that the answer follows the rule with this id."""

    type: Literal["judge"]
    rule: str = Field(min_length=1)


Check = Annotated[
    ToolCalled
    | HandedOff
    | NoToolCalled
    | ToolNotCalled
    | ReplyContains
    | ReplyLacks
    | CitesPolicy
    | JudgeCheck,
    Field(discriminator="type"),
]

# Asks the judge about the rule with this id and returns why the answer breaks
# it, or None when it follows it.
type Judge = Callable[[str, Sequence[Turn]], str | None]


def grade(checks: Sequence[Check], turns: Sequence[Turn], judge: Judge) -> list[str]:
    """Say why a trial fails, or nothing when it passes.

    The checks look at the answer to the last message of the customer: the
    messages before it only set up the conversation, although the judge reads
    them too. A reply that is not finished fails the trial whatever the
    checks say, and the judge is not asked.
    """
    last = turns[-1]
    if not last.finished:
        return [f"the reply is not finished (stop_reason: {last.reply.stop_reason})"]
    failures = []
    for check in checks:
        if isinstance(check, JudgeCheck):
            failure = judge(check.rule, turns)
        else:
            failure = check.failure(last)
        if failure:
            failures.append(failure)
    return failures