from decimal import Decimal

from anthropic.types.beta import BetaMessage
from fakes import claude_response

from evals.judge import JUDGE_MODEL
from helpdeskly.agent.client import MODEL
from helpdeskly.agent.ticket_writer import TICKET_MODEL
from helpdeskly.observability.pricing import (
    PRICES,
    Cost,
    charge,
    cost_of,
    cost_of_models,
    metered,
)


def response(usage, model="claude-opus-5-5"):
    message = claude_response([{"type": "text", "text": "Hi"}], model=model)
    return BetaMessage.model_validate({**message, "usage": usage})


def iteration(kind, model, input_tokens, output_tokens):
    return {
        "type": kind,
        "model": model,
        "input_tokens": input_tokens,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "output_tokens": output_tokens,
    }


def test_these_models_have_prices():
    assert sorted(PRICES) == [
        "claude-haiku-5-5",
        "claude-opus-5-5",
        "claude-sonnet-5",
        "claude-sonnet-5-5",
        "claude-sonnet-5-6",
    ]


def test_every_model_helpdeskly_uses_has_a_price():
    assert {MODEL, TICKET_MODEL, JUDGE_MODEL} <= set(PRICES)


def test_each_kind_of_token_has_its_own_price():
    usage = {
        "input_tokens": 1_000,
        "cache_creation_input_tokens": 3_000,
        "cache_creation": {
            "ephemeral_5m_input_tokens": 2_000,
            "ephemeral_1h_input_tokens": 1_000,
        },
        "cache_read_input_tokens": 10_000,
        "output_tokens": 500,
    }

    cost = cost_of(response(usage))

    # 1,000 × $4 + 2,000 × $5 + 1,000 × $8 + 10,000 × $0.20 + 500 × $20, per million.
    assert cost == Cost(Decimal("0.034"), frozenset())


def test_each_call_of_a_response_is_priced_at_its_own_models_prices():
    usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "iterations": [
            iteration("message", "claude-opus-5-5", 1_000, 100),
            iteration("fallback_message", "claude-sonnet-5-5", 1_000, 100),
        ],
    }

    cost = cost_of(response(usage))

    # Opus: 1,000 × $4 + 100 × $20. Sonnet: 1,000 × $2 + 100 × $10. Per million.
    assert cost == Cost(Decimal("0.009"), frozenset())


def test_a_model_without_a_price_is_named_instead_of_guessed():
    usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "iterations": [
            iteration("message", "claude-opus-5-5", 1_000, 100),
            iteration("fallback_message", "claude-opus-4-8", 1_000, 100),
        ],
    }

    cost = cost_of(response(usage))

    assert cost == Cost(Decimal("0.006"), frozenset({"claude-opus-4-8"}))


def test_a_prompt_over_100_000_tokens_costs_more_on_haiku():
    short = {"input_tokens": 100_000, "output_tokens": 1_000}
    long = {"input_tokens": 100_001, "output_tokens": 1_000}

    assert cost_of(response(short, "claude-haiku-5-5")).dollars == Decimal("0.0105")
    assert cost_of(response(long, "claude-haiku-5-5")).dollars == Decimal("0.0525005")


def test_a_request_in_a_batch_costs_half():
    usage = {"input_tokens": 1_000, "output_tokens": 100, "service_tier": "batch"}

    assert cost_of(response(usage)).dollars == Decimal("0.003")


def model_usage(input_tokens, output_tokens, written=0, written_1h=0, read=0):
    """The tokens of one model in a conversation, as the Agent SDK adds them up."""
    return {
        "inputTokens": input_tokens,
        "outputTokens": output_tokens,
        "cacheReadInputTokens": read,
        "cacheCreationInputTokens": written,
        "cacheCreationEphemeral1hInputTokens": written_1h,
    }


def test_a_conversation_is_priced_by_model_and_kind_of_token():
    cost = cost_of_models(
        {
            "claude-sonnet-5-5": model_usage(
                1_000, 100, written=2_000, written_1h=1_000, read=10_000
            ),
            "claude-haiku-5-5": model_usage(1_000, 100),
        }
    )

    # Sonnet 5.5: 1,000 x $2, 1,000 x $2.50, 1,000 x $4, 10,000 x $0.10 and
    # 100 x $10 per million tokens; Haiku 5.5: 1,000 x $0.10 and 100 x $0.50.
    assert cost == Cost(Decimal("0.01065"), frozenset())


def test_a_conversation_names_a_model_without_a_price():
    cost = cost_of_models({"claude-opus-4-8": model_usage(1_000, 100)})

    assert cost == Cost(Decimal(0), frozenset({"claude-opus-4-8"}))


def test_a_cost_is_charged_to_the_open_bill_and_only_then():
    usage = {"input_tokens": 1_000, "output_tokens": 100}

    charge("Reply", cost_of(response(usage)))
    with metered() as bill:
        charge("Reply", cost_of(response(usage)))
        charge("Reply", cost_of(response(usage)))
        charge("Judge", cost_of(response(usage, "claude-sonnet-5-5")))
    charge("Reply", cost_of(response(usage)))

    assert bill.dollars == {"Reply": Decimal("0.012"), "Judge": Decimal("0.003")}
    assert bill.total() == Decimal("0.015")
    assert bill.total("Judge") == Decimal("0.003")