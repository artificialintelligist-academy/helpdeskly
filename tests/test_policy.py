from helpdeskly.shop import policy
from helpdeskly.shop.policy import returns_policy, returns_policy_document


def test_the_policy_takes_the_return_window_from_the_shop_rules(monkeypatch):
    monkeypatch.setattr(policy, "RETURN_WINDOW_DAYS", 45)

    text = returns_policy()

    assert text.startswith(
        "You can return an order up to 45 days after it was delivered.\n"
    )
    assert "{" not in text


def test_claude_gets_the_policy_as_a_document_it_can_cite():
    assert returns_policy_document() == {
        "type": "document",
        "source": {
            "type": "text",
            "media_type": "text/plain",
            "data": returns_policy(),
        },
        "title": "Tostadero Norte returns policy",
        "citations": {"enabled": True},
    }