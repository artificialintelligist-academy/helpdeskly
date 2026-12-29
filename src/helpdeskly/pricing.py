"""What each Claude model costs, and what Helpdeskly's requests to it cost."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from decimal import Decimal

from anthropic.types.beta import BetaMessage
from claude_agent_sdk import ModelUsage

MILLION = Decimal(1_000_000)
BATCH_DISCOUNT = Decimal("0.5")
LONG_PROMPT_TOKENS = 100_000


@dataclass(frozen=True)
class Prices:
    """What a model charges, in US dollars per million tokens."""

    input: Decimal
    cache_write_5m: Decimal
    cache_write_1h: Decimal
    cache_read: Decimal
    output: Decimal


# From https://platform.claude.com/docs/en/about-claude/pricing on 2026-12-29.
PRICES = {
    "claude-opus-5-5": Prices(
        input=Decimal("4"),
        cache_write_5m=Decimal("5"),
        cache_write_1h=Decimal("8"),
        cache_read=Decimal("0.20"),
        output=Decimal("20"),
    ),
    "claude-sonnet-5-5": Prices(
        input=Decimal("2"),
        cache_write_5m=Decimal("2.50"),
        cache_write_1h=Decimal("4"),
        cache_read=Decimal("0.10"),
        output=Decimal("10"),
    ),
    "claude-sonnet-5-6": Prices(
        input=Decimal("2"),
        cache_write_5m=Decimal("2.50"),
        cache_write_1h=Decimal("4"),
        cache_read=Decimal("0.10"),
        output=Decimal("10"),
    ),
    # Not chosen for any job: it answers what claude-sonnet-5-5 declines.
    "claude-sonnet-5": Prices(
        input=Decimal("2"),
        cache_write_5m=Decimal("2.50"),
        cache_write_1h=Decimal("4"),
        cache_read=Decimal("0.20"),
        output=Decimal("10"),
    ),
    "claude-haiku-5-5": Prices(
        input=Decimal("0.10"),
        cache_write_5m=Decimal("0.125"),
        cache_write_1h=Decimal("0.20"),
        cache_read=Decimal("0.01"),
        output=Decimal("0.50"),
    ),
}
# Claude Haiku 5.5 charges more for a prompt of more than LONG_PROMPT_TOKENS.
LONG_PROMPT_PRICES = {
    "claude-haiku-5-5": Prices(
        input=Decimal("0.50"),
        cache_write_5m=Decimal("0.625"),
        cache_write_1h=Decimal("1"),
        cache_read=Decimal("0.05"),
        output=Decimal("2.50"),
    ),
}


@dataclass(frozen=True)
class Cost:
    """What a response cost, and the models it used that have no price here."""

    dollars: Decimal
    unpriced: frozenset[str]


def cost_of(message: BetaMessage) -> Cost:
    """What a response of the API cost, from the tokens it used.

    A response can come from more than one call to a model, such as a
    fallback model taking over. The API lists each call in usage.iterations,
    with the model that made it, so each call is priced at its own model's
    prices.

    A request in a Message Batch costs half, every token of it, and the API
    says so in usage.service_tier.
    """
    dollars = Decimal(0)
    unpriced: set[str] = set()
    for call in message.usage.iterations or [message.usage]:
        model = getattr(call, "model", None) or message.model
        written = call.cache_creation_input_tokens or 0
        written_1h = (
            call.cache_creation.ephemeral_1h_input_tokens if call.cache_creation else 0
        )
        tokens = Tokens(
            input=call.input_tokens,
            cache_write_5m=written - written_1h,
            cache_write_1h=written_1h,
            cache_read=call.cache_read_input_tokens or 0,
            output=call.output_tokens,
        )
        prices = prices_for(model, tokens.prompt)
        if prices is None:
            unpriced.add(model)
            continue
        dollars += tokens.cost(prices)
    if message.usage.service_tier == "batch":
        dollars *= BATCH_DISCOUNT
    return Cost(dollars, frozenset(unpriced))


def cost_of_models(model_usage: Mapping[str, ModelUsage]) -> Cost:
    """What a conversation held through the Agent SDK cost, from its tokens.

    The SDK adds up the tokens of every request of the conversation by
    model, so each model's tokens are priced at its own prices, the same
    prices as every other request of Helpdeskly. The totals cannot tell
    whether a single request was long enough for Claude Haiku 5.5's higher
    prices, so they are priced as short ones.
    """
    dollars = Decimal(0)
    unpriced: set[str] = set()
    for model, usage in model_usage.items():
        prices = PRICES.get(model)
        if prices is None:
            unpriced.add(model)
            continue
        written = usage["cacheCreationInputTokens"]
        written_1h = usage.get("cacheCreationEphemeral1hInputTokens", 0)
        tokens = Tokens(
            input=usage["inputTokens"],
            cache_write_5m=written - written_1h,
            cache_write_1h=written_1h,
            cache_read=usage["cacheReadInputTokens"],
            output=usage["outputTokens"],
        )
        dollars += tokens.cost(prices)
    return Cost(dollars, frozenset(unpriced))


@dataclass(frozen=True)
class Tokens:
    """The tokens of a request, of each kind that has its own price."""

    input: int
    cache_write_5m: int
    cache_write_1h: int
    cache_read: int
    output: int

    @property
    def prompt(self) -> int:
        """Every token of the prompt, whether paid in full, written or read."""
        return self.input + self.cache_write_5m + self.cache_write_1h + self.cache_read

    def cost(self, prices: Prices) -> Decimal:
        dollars = (
            self.input * prices.input
            + self.cache_write_5m * prices.cache_write_5m
            + self.cache_write_1h * prices.cache_write_1h
            + self.cache_read * prices.cache_read
            + self.output * prices.output
        )
        return dollars / MILLION


def prices_for(model: str, prompt_tokens: int) -> Prices | None:
    """A model's prices for a prompt of this size, or None when it has no price.

    A model that has no price here is left out of the dollars and named
    instead, so a new model never goes unnoticed.
    """
    prices = PRICES.get(model)
    if prompt_tokens > LONG_PROMPT_TOKENS:
        return LONG_PROMPT_PRICES.get(model, prices)
    return prices


@dataclass
class Bill:
    """What the requests made while it was open cost, by kind of request."""

    dollars: dict[str, Decimal] = field(default_factory=dict)
    unpriced: set[str] = field(default_factory=set)

    def add(self, request: str, cost: Cost) -> None:
        self.dollars[request] = self.dollars.get(request, Decimal(0)) + cost.dollars
        self.unpriced |= cost.unpriced

    def total(self, *requests: str) -> Decimal:
        """What these kinds of request cost together, or all when none is named."""
        return sum(
            (
                dollars
                for request, dollars in self.dollars.items()
                if not requests or request in requests
            ),
            Decimal(0),
        )


_open_bill: ContextVar[Bill | None] = ContextVar("open_bill", default=None)


@contextmanager
def metered() -> Iterator[Bill]:
    """Open a bill that every request made inside the with block is added to.

    It works like a taxi meter: it runs while the block runs, and nothing is
    charged when no bill is open, as when a customer chats in the terminal.
    """
    bill = Bill()
    token = _open_bill.set(bill)
    try:
        yield bill
    finally:
        _open_bill.reset(token)


def charge(request: str, cost: Cost) -> None:
    """Add what a request cost to the open bill, if there is one."""
    bill = _open_bill.get()
    if bill is not None:
        bill.add(request, cost)


def dollars(amount: Decimal) -> str:
    """Show an amount of US dollars to a hundredth of a cent, such as $0.0128."""
    return f"${amount:.4f}"