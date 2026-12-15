"""Talk to the Anthropic API: the client, its settings and what its answers mean."""

import logging
import os
import time
from typing import Literal, get_args

import anthropic
from anthropic.lib.credentials import WorkloadIdentityError, default_credentials
from anthropic.types.beta import BetaCacheControlEphemeralParam, BetaMessage

from helpdeskly.pricing import charge

Effort = Literal["low", "medium", "high", "xhigh", "max"]

# The model that answers customers: the cheapest that passes the golden set.
MODEL = "claude-sonnet-5-5"
EFFORTS: tuple[Effort, ...] = get_args(Effort)
MAX_TOKENS = 16000
TIMEOUT_SECONDS = 60
CONNECT_TIMEOUT_SECONDS = 5
MAX_RETRIES = 2
FALLBACK_BETA = "server-side-fallback-2026-07-01"
COMPACTION_BETA = "compact-2026-09-04"
CACHE_CONTROL: BetaCacheControlEphemeralParam = {"type": "ephemeral"}
API_KEY_VARIABLE = "ANTHROPIC_API_KEY"
UNAVAILABLE_ERROR_TYPES = ("api_error", "overloaded_error", "timeout_error")

logger = logging.getLogger(__name__)


def make_client(
    http_client: anthropic.DefaultHttpxClient | None = None,
) -> anthropic.Anthropic:
    """Create a client that retries passing failures and gives up on a silent API."""
    return anthropic.Anthropic(
        timeout=anthropic.Timeout(TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
        max_retries=MAX_RETRIES,
        http_client=http_client,
    )


def has_credentials() -> bool:
    """Tell whether the client will find credentials to call the API.

    On a computer they are the API key in ANTHROPIC_API_KEY. In CI there is
    no key: the SDK trades the job's own identity for a token that lasts a
    few minutes, set up through other variables (workload identity
    federation). The SDK reads both, and a key, when there is one, wins.
    """
    return bool(os.environ.get(API_KEY_VARIABLE)) or default_credentials() is not None


def log_usage(request: str, message: BetaMessage, started: float) -> None:
    """Log the tokens a request to Claude used and how long it took, and charge it.

    The usage of each response is the only proof that the cache works: the
    tokens read from the cache cost much less than the rest of the input,
    and the tokens written to it cost a little more.

    When a request runs more than one call, such as a summary or a fallback
    model taking over, the API lists each call in usage.iterations and the
    top-level counts leave some of them out. A summary, for example, reports
    zero there, so the calls are added up instead.

    Every request to Claude ends up here, so here is also where its cost is
    added to the open bill, when something such as the evals opened one.
    """
    charge(request, message)
    calls = message.usage.iterations or [message.usage]
    logger.info(
        "%s request: %d input tokens, %d read from the cache, %d written to the "
        "cache, %d output tokens, %.1f s",
        request,
        sum(call.input_tokens for call in calls),
        sum(call.cache_read_input_tokens or 0 for call in calls),
        sum(call.cache_creation_input_tokens or 0 for call in calls),
        sum(call.output_tokens for call in calls),
        time.perf_counter() - started,
    )


def reply_text(message: BetaMessage) -> str:
    """Join the text blocks of a response, skipping thinking and fallback blocks."""
    return "".join(block.text for block in message.content if block.type == "text")


def answered_by_fallback(message: BetaMessage) -> bool:
    """Tell whether a fallback model, not the requested one, wrote the reply."""
    fallback_ran = any(
        iteration.type == "fallback_message"
        for iteration in message.usage.iterations or []
    )
    return fallback_ran and message.stop_reason != "refusal"


def explain_status_error(error: anthropic.APIStatusError) -> str:
    """Say in one line why the API answered with an error and what to do next.

    It branches on the error type, which also names errors that arrive in the
    middle of a streamed reply, when the HTTP status is already 200.
    """
    if error.type == "authentication_error":
        reason = f"The API key was rejected. Check {API_KEY_VARIABLE} in .env."
    elif error.type == "rate_limit_error":
        reason = "Too many requests for this account. Try again in a minute."
    elif error.type in UNAVAILABLE_ERROR_TYPES or error.status_code >= 500:
        reason = (
            f"Claude is not available ({error.type or error.status_code}). "
            "Try again later."
        )
    else:
        reason = f"The API refused the request ({error.type}): {error.api_message}"
    return f"{reason} Request id: {error.request_id}"


def explain_connection_error(error: anthropic.APIConnectionError) -> str:
    """Say in one line why no answer arrived from the API."""
    if isinstance(error, anthropic.APITimeoutError):
        return f"Claude sent nothing for {TIMEOUT_SECONDS} s. Try again later."
    return "Could not reach the Anthropic API. Check your internet connection."


def explain_api_error(
    error: anthropic.APIStatusError
    | anthropic.APIConnectionError
    | WorkloadIdentityError,
) -> str:
    """Say in one line why a call to the API failed."""
    if isinstance(error, WorkloadIdentityError):
        return f"Could not sign in to the Anthropic API. {error}"
    if isinstance(error, anthropic.APIStatusError):
        return explain_status_error(error)
    return explain_connection_error(error)