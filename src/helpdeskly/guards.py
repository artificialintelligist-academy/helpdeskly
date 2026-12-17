"""Rules that hold for every tool call Claude makes, whatever the prompt says."""

import logging

from claude_agent_sdk import HookCallback, HookContext, HookInput, HookJSONOutput

from helpdeskly.orders import normalize_email

# A customer may mistype their email and then write it again: a few addresses
# in one conversation are normal, a list of them is someone guessing.
MAX_EMAILS_PER_CONVERSATION = 3

logger = logging.getLogger(__name__)


def too_many_emails_message() -> str:
    """Tell Claude why the shop stopped the call, and what to do next."""
    return (
        f"This conversation has already used {MAX_EMAILS_PER_CONVERSATION} "
        "different email addresses, so the shop looks up no order with "
        "another one. Do not ask the customer for more email addresses: tell "
        "them that a person from the team will check and reply by email."
    )


def email_guard() -> HookCallback:
    """Stop the shop's tools once a conversation tries too many email addresses.

    Every shop tool needs the email address used to place the order, so the
    email is what proves that an order belongs to the customer. Someone who
    knows an order number could ask Claude to try a list of addresses until
    one matches. The prompt tells Claude never to guess, but only this check
    makes sure: before each call it counts the different addresses the
    conversation has used, in any letter case, and denies a new one past
    MAX_EMAILS_PER_CONVERSATION. It runs before the call, not after the
    result, because Claude can ask for several calls at once and all of them
    are checked before any of them runs. An input with no email address is
    left to the tool's schema, which rejects it.
    """
    emails: set[str] = set()

    async def pre_tool_use(
        input_data: HookInput, tool_use_id: str | None, context: HookContext
    ) -> HookJSONOutput:
        email = input_data.get("tool_input", {}).get("email")
        if not isinstance(email, str):
            return {}
        email = normalize_email(email)
        if email in emails or len(emails) < MAX_EMAILS_PER_CONVERSATION:
            emails.add(email)
            return {}
        logger.warning(
            "Denied %s: too many email addresses in one conversation",
            input_data.get("tool_name"),
        )
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": too_many_emails_message(),
            }
        }

    return pre_tool_use