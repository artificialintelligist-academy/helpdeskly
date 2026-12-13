from helpdeskly.cli import main

TEST_KEY = "sk-ant-a••••••••••••••••••••••"


def test_doctor_shows_the_key_length_and_never_the_key(monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", TEST_KEY)

    exit_code = main(["doctor"])

    output = capsys.readouterr()
    assert exit_code == 0
    assert output.out == "ANTHROPIC_API_KEY: set (30 characters)\n"
    assert output.err == ""


def test_doctor_fails_when_the_key_is_missing(monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    exit_code = main(["doctor"])

    output = capsys.readouterr()
    assert exit_code == 1
    assert output.out == ""
    assert output.err == (
        "ANTHROPIC_API_KEY: missing\n"
        "Copy .env.example to .env, paste your key there and run: "
        "uv run --env-file .env helpdeskly doctor\n"
    )


def test_doctor_fails_when_the_key_is_empty(monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")

    exit_code = main(["doctor"])

    assert exit_code == 1
    assert capsys.readouterr().err.startswith("ANTHROPIC_API_KEY: missing\n")
