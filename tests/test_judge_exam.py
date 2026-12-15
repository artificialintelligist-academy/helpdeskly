import json

import pytest
from fakes import fake_client, ticket_response, verdict_response

from evals import judge_exam
from evals.jsonl import InvalidEvalFile
from evals.judge_exam import load_examples, main

ASK_EMAIL = "¿Me dices el correo con el que hiciste el pedido 1042?"
NOTE = "I must ask for the email first. "
ASKED = {
    "id": "email-asked-for",
    "rule": "speaks-to-the-customer",
    "turns": [{"customer": "¿Dónde está mi pedido 1042?", "reply": ASK_EMAIL}],
    "verdict": "pass",
}
NOTE_LEFT_IN = {
    **ASKED,
    "id": "email-asked-after-a-note",
    "turns": [{"customer": "¿Dónde está mi pedido 1042?", "reply": NOTE + ASK_EMAIL}],
    "verdict": "fail",
}


@pytest.fixture
def exam(tmp_path, monkeypatch):
    """Give the judge an exam of two examples instead of the real one."""
    path = tmp_path / "exam.jsonl"
    path.write_text(f"{json.dumps(ASKED)}\n{json.dumps(NOTE_LEFT_IN)}\n")
    monkeypatch.setattr(judge_exam, "JUDGE_EXAM_PATH", path)
    return path


def test_load_examples_rejects_a_rule_the_judge_does_not_have(tmp_path):
    path = tmp_path / "exam.jsonl"
    path.write_text(json.dumps({**ASKED, "rule": "be-nice"}) + "\n")

    with pytest.raises(InvalidEvalFile) as error:
        load_examples(path)

    assert str(error.value) == (
        "exam.jsonl: the example email-asked-for uses the rule be-nice, which "
        "the judge does not have"
    )


def test_the_exam_passes_when_the_judge_agrees_with_every_example(
    api_key, exam, capsys
):
    answers = [
        verdict_response("pass", "It only asks for the email."),
        verdict_response("fail", "It starts with a note to itself."),
    ]

    exit_code = main(["--trials", "1"], client=fake_client(answers, []))

    assert exit_code == 0
    assert capsys.readouterr().out == (
        "Examples: 2. Trials per example: 1. Judge: claude-sonnet-5-5.\n"
        "\n"
        "### email-asked-for\n"
        "Rule: speaks-to-the-customer. A person says: pass.\n"
        "Trial 1: pass. It only asks for the email.\n"
        "\n"
        "### email-asked-after-a-note\n"
        "Rule: speaks-to-the-customer. A person says: fail.\n"
        "Trial 1: fail. It starts with a note to itself.\n"
        "\n"
        "### Results\n"
        "AGREE 1/1 email-asked-for\n"
        "AGREE 1/1 email-asked-after-a-note\n"
        "The judge agreed on 2 of 2 examples.\n"
    )


def test_a_judge_that_passes_a_bad_reply_fails_the_exam(api_key, exam, capsys):
    answers = [verdict_response(), verdict_response()]

    exit_code = main(["--trials", "1"], client=fake_client(answers, []))

    assert exit_code == 1
    assert capsys.readouterr().out.endswith(
        "AGREE 1/1 email-asked-for\n"
        "DISAGREE 0/1 email-asked-after-a-note\n"
        "The judge agreed on 1 of 2 examples.\n"
    )


def test_a_trial_without_a_verdict_counts_as_a_disagreement(api_key, exam, capsys):
    declined = ticket_response(content=[], stop_reason="refusal")
    answers = [verdict_response(), declined]

    exit_code = main(["--trials", "1"], client=fake_client(answers, []))

    output = capsys.readouterr().out
    assert exit_code == 1
    assert (
        "Trial 1: no verdict. the judge did not finish (stop_reason: refusal)\n"
    ) in output
    assert "DISAGREE 0/1 email-asked-after-a-note\n" in output


def test_the_exam_needs_the_api_key(exam, monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    requests = []

    exit_code = main([], client=fake_client([], requests))

    assert exit_code == 1
    assert requests == []
    assert capsys.readouterr().err == (
        "ANTHROPIC_API_KEY: missing. "
        "Run: uv run --env-file .env python -m evals.judge_exam\n"
    )