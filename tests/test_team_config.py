"""The rules of .claude/settings.json, applied by the real Claude Code.

Claude Code skips a rule it cannot read and goes on without it, so a typing
mistake would leave the team without that rule. These tests give the file to
Claude Code and check what it lets Claude do.
"""

import asyncio
import json
import shutil
from pathlib import Path

import pytest
from claude_agent_sdk import ClaudeAgentOptions, query
from fakes import claude_response

from helpdeskly.agent.conversation import AGENT_ENVIRONMENT

SETTINGS = Path(__file__).parent.parent / ".claude" / "settings.json"
SECRET = "made-up-key-of-the-team"


@pytest.fixture
def project(tmp_path):
    """A folder with the team's settings, a made-up key and the empty example."""
    folder = tmp_path / "project"
    (folder / ".claude").mkdir(parents=True)
    shutil.copy(SETTINGS, folder / ".claude")
    (folder / ".env").write_text(f"ANTHROPIC_API_KEY={SECRET}\n")
    (folder / ".env.example").write_text("ANTHROPIC_API_KEY=\n")
    return folder


def run_claude_code(fake_api, project, *calls):
    """Make Claude ask for these calls, one by one, and return their results.

    Every Bash command is allowed beforehand, so only a rule of the team's
    settings can stop one.
    """
    fake_api.reply(
        *(
            claude_response(
                [{"type": "tool_use", "id": f"toolu_{n}", "name": name, "input": given}],
                stop_reason="tool_use",
            )
            for n, (name, given) in enumerate(calls)
        ),
        claude_response([{"type": "text", "text": "Done."}]),
    )
    options = ClaudeAgentOptions(
        cwd=project,
        setting_sources=["project"],
        tools=["Read", "Bash"],
        allowed_tools=["Bash"],
        permission_mode="default",
        env=AGENT_ENVIRONMENT,
    )

    async def run():
        async for _ in query(prompt="Help me with this project.", options=options):
            pass

    asyncio.run(run())
    results = {
        block["tool_use_id"]: block
        for message in fake_api.requests[-1]["messages"]
        if isinstance(message["content"], list)
        for block in message["content"]
        if block["type"] == "tool_result"
    }
    return [results[f"toolu_{n}"] for n in range(len(calls))]


def test_claude_code_cannot_open_the_keys_but_can_open_the_example(fake_api, project):
    read, cat, example = run_claude_code(
        fake_api,
        project,
        ("Read", {"file_path": str(project / ".env")}),
        ("Bash", {"command": "cat .env"}),
        ("Read", {"file_path": str(project / ".env.example")}),
    )

    assert read["is_error"] and "denied" in read["content"]
    assert cat["is_error"] and "denied" in cat["content"]
    assert SECRET not in json.dumps(fake_api.requests)
    assert "ANTHROPIC_API_KEY=" in json.dumps(example["content"])


@pytest.mark.parametrize(
    "command",
    [
        "uv run --env-file .env python -m evals",
        "uv run --env-file .env python -m evals.red_team",
        "git push origin main",
    ],
)
def test_claude_code_asks_before_it_spends_money_or_pushes(fake_api, project, command):
    [result] = run_claude_code(fake_api, project, ("Bash", {"command": command}))

    assert result["is_error"]
    assert "requested permissions" in result["content"]


def test_claude_code_signs_no_commit_and_no_pull_request(fake_api, project):
    run_claude_code(fake_api, project)

    request = json.dumps(fake_api.requests[0])
    assert "Co-Authored-By" not in request
    assert "Generated with" not in request