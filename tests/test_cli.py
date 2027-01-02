import pytest
from fakes import (
    ANSWER,
    ORDER_ANSWER,
    QUESTION,
    claude_response,
    fake_client,
    find_order_call,
    logged_requests,
    shop_call,
    ticket_response,
)

from evals.databases import empty_database
from helpdeskly.cli import main
from helpdeskly.db.migrate import migrate


def test_verbose_logs_the_tokens_and_time_of_each_request(fake_api, caplog):
    main(["seed"])
    tool_call = claude_response(
        [shop_call(find_order_call("toolu_01A", 1042))], stop_reason="tool_use"
    )
    answer = claude_response([{"type": "text", "text": ORDER_ANSWER}])
    answer["usage"] = {
        "input_tokens": 85,
        "cache_read_input_tokens": 1290,
        "cache_creation_input_tokens": 230,
        "output_tokens": 60,
    }
    fake_api.reply(tool_call, answer)

    exit_code = main(
        ["--verbose", "ask", QUESTION], client=fake_client([ticket_response()], [])
    )

    assert exit_code == 0
    assert logged_requests(caplog) == [
        (
            "Reply request: 205 input tokens, 1290 read from the cache, 230 "
            "written to the cache, 100 output tokens, 2 requests, 0.0 s"
        ),
        (
            "Ticket request: 120 input tokens, 0 read from the cache, 0 written to "
            "the cache, 40 output tokens, 0.0 s"
        ),
    ]


def test_without_verbose_no_request_is_logged(fake_api, caplog):
    fake_api.reply(claude_response([{"type": "text", "text": ANSWER}]))

    exit_code = main(["ask", QUESTION], client=fake_client([ticket_response()], []))

    assert exit_code == 0
    assert caplog.messages == []


@pytest.mark.parametrize("variable", ["ANTHROPIC_API_KEY", "STRIPE_API_KEY"])
def test_ask_does_not_call_claude_without_a_key(api_key, monkeypatch, capsys, variable):
    monkeypatch.delenv(variable)
    requests = []
    reply = claude_response([{"type": "text", "text": ANSWER}])
    client = fake_client([reply], requests)

    exit_code = main(["ask", QUESTION], client=client)

    assert exit_code == 1
    assert requests == []
    assert capsys.readouterr().err.startswith(f"{variable}: missing\n")


def test_web_serves_the_page_only_to_this_computer_unless_told(api_key, monkeypatch):
    served = []

    def run(server):
        server.started = True
        config = server.config
        served.append((config.host, config.port, config.timeout_lame_duck))

    monkeypatch.setattr("helpdeskly.cli.uvicorn.Server.run", run)

    assert main(["web"]) == 0
    assert main(["web", "--host", "0.0.0.0", "--keep-serving", "5"]) == 0

    assert served == [("127.0.0.1", 8000, 0), ("0.0.0.0", 8000, 5)]


@pytest.mark.parametrize("revision", [None, "0002"], ids=["no tables", "old tables"])
def test_web_does_not_start_without_the_last_migrations(
    api_key, monkeypatch, capsys, revision
):
    monkeypatch.setattr("helpdeskly.cli.uvicorn.Server.run", lambda server: None)
    with empty_database() as url:
        monkeypatch.setenv("HELPDESKLY_DATABASE_URL", url)
        if revision:
            migrate(url, revision)

        assert main(["web"]) == 1

    assert "helpdeskly migrate" in capsys.readouterr().err


def test_web_says_how_to_start_the_database(api_key, monkeypatch, capsys):
    monkeypatch.setenv("HELPDESKLY_DATABASE_URL", "postgresql://127.0.0.1:1/none")

    assert main(["web"]) == 1

    assert "docker compose up" in capsys.readouterr().err


def test_the_commands_are_these(capsys):
    with pytest.raises(SystemExit):
        main(["--help"])

    commands = (
        "{doctor,ask,chat,web,migrate,seed,pay-test-orders,tickets,handoffs,costs,mcp}"
    )
    assert commands in capsys.readouterr().out