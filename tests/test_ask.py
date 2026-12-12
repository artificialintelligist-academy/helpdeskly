import json

import anthropic
import httpx2
import pytest

from helpdeskly import main
from helpdeskly.support import SYSTEM_PROMPT

TEST_KEY = "sk-ant-a••••••••••••••••••••••"
QUESTION = "Where is my order 1042?"
ANSWER = "A person from the team will check order 1042 and reply by email."


def claude_response(content, stop_reason="end_turn", stop_details=None):
    return {
        "id": "msg_01HelpdesklyTest",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-5",
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "stop_details": stop_details,
        "usage": {"input_tokens": 120, "output_tokens": 40},
    }


def fake_client(response, requests):
    """A real SDK client whose HTTP calls are answered locally."""

    def handler(request):
        requests.append(request)
        return httpx2.Response(200, json=response)

    return anthropic.Anthropic(
        api_key=TEST_KEY,
        max_retries=0,
        http_client=anthropic.DefaultHttpxClient(
            transport=httpx2.MockTransport(handler)
        ),
    )


@pytest.fixture
def api_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", TEST_KEY)


def test_ask_sends_the_question_with_the_shop_instructions(api_key):
    requests = []
    client = fake_client(claude_response([{"type": "text", "text": ANSWER}]), requests)

    main(["ask", QUESTION], client=client)

    assert len(requests) == 1
    assert requests[0].url == "https://api.anthropic.com/v1/messages"
    assert json.loads(requests[0].content) == {
        "model": "claude-opus-5-5",
        "max_tokens": 16000,
        "system": SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": QUESTION}],
    }


def test_ask_prints_only_the_text_of_the_reply(api_key, capsys):
    content = [
        {"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJl"},
        {"type": "text", "text": ANSWER},
    ]
    client = fake_client(claude_response(content), [])

    exit_code = main(["ask", QUESTION], client=client)

    output = capsys.readouterr()
    assert exit_code == 0
    assert output.out == ANSWER + "\n"
    assert output.err == ""


def test_ask_warns_when_the_reply_is_cut_off(api_key, capsys):
    content = [{"type": "text", "text": "A person from the"}]
    client = fake_client(claude_response(content, stop_reason="max_tokens"), [])

    exit_code = main(["ask", QUESTION], client=client)

    output = capsys.readouterr()
    assert exit_code == 1
    assert output.out == "A person from the\n"
    assert output.err == "Reply cut off: it reached the limit of 16000 tokens.\n"


def test_ask_warns_when_claude_stops_for_another_reason(api_key, capsys):
    response = claude_response(
        [],
        stop_reason="refusal",
        stop_details={"type": "refusal", "category": None, "explanation": None},
    )
    client = fake_client(response, [])

    exit_code = main(["ask", QUESTION], client=client)

    output = capsys.readouterr()
    assert exit_code == 1
    assert output.out == ""
    assert output.err == "Claude stopped without finishing (stop_reason: refusal).\n"


def test_ask_does_not_call_claude_without_a_key(monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    requests = []
    client = fake_client(claude_response([{"type": "text", "text": ANSWER}]), requests)

    exit_code = main(["ask", QUESTION], client=client)

    assert exit_code == 1
    assert requests == []
    assert capsys.readouterr().err.startswith("ANTHROPIC_API_KEY: missing\n")


def test_the_commands_are_doctor_and_ask(capsys):
    with pytest.raises(SystemExit):
        main(["--help"])

    assert "{doctor,ask}" in capsys.readouterr().out