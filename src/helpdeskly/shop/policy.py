"""The shop's returns policy, as the document Claude reads and cites."""

from importlib.resources import files

from anthropic.types.beta import BetaRequestDocumentBlockParam

from helpdeskly.shop.orders import RETURN_WINDOW_DAYS

RETURNS_POLICY_TITLE = "Tostadero Norte returns policy"


def returns_policy() -> str:
    """The text of the returns policy, with the shop's rules filled in.

    The text lives in returns_policy.md, so the shop's team can change its
    wording. The return window comes from orders.py, the same rule that
    check_return applies, so the policy and the tool can never disagree.
    """
    template = files("helpdeskly.shop").joinpath("returns_policy.md").read_text("utf-8")
    return template.format(return_window_days=RETURN_WINDOW_DAYS)


def returns_policy_document() -> BetaRequestDocumentBlockParam:
    """The returns policy as a document whose sentences Claude can cite."""
    return {
        "type": "document",
        "source": {
            "type": "text",
            "media_type": "text/plain",
            "data": returns_policy(),
        },
        "title": RETURNS_POLICY_TITLE,
        "citations": {"enabled": True},
    }