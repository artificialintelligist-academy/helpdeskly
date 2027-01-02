"""The plugin of the shop's team, installed and used by the real Claude Code.

It is installed the way the team does it, from the marketplace of this
repository, so these tests also notice a file that Claude Code does not find.
"""

import asyncio
import json
import subprocess
from pathlib import Path

import claude_agent_sdk
import pytest
from claude_agent_sdk import ClaudeAgentOptions, query
from fakes import claude_response

from helpdeskly.agent.conversation import AGENT_ENVIRONMENT
from helpdeskly.cli import main
from helpdeskly.db.storage import READER_VARIABLE, reader_url
from helpdeskly.mcp_server import SERVED_TOOLS

REPOSITORY = Path(__file__).parent.parent
PLUGIN = REPOSITORY / "plugins" / "helpdeskly"
CLAUDE_CODE = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
TOOL_PREFIX = "mcp__plugin_helpdeskly_shop__"
LUCIA_1042 = {"order_number": 1042, "email": "lucia.martin@example.com"}


def claude_plugin(*arguments):
    """Run one of Claude Code's plugin commands, which must succeed."""
    subprocess.run([CLAUDE_CODE, "plugin", *arguments], check=True, timeout=60)


@pytest.mark.parametrize("path", [REPOSITORY, PLUGIN], ids=["marketplace", "plugin"])
def test_claude_code_accepts_the_manifests(fake_api, path):
    claude_plugin("validate", str(path))


def test_the_skill_uses_every_lookup_without_asking(fake_api, tmp_path):
    # Helpdeskly's own agent never gets the address of the database.
    database = {READER_VARIABLE: reader_url()}
    main(["seed"])
    claude_plugin("marketplace", "add", str(REPOSITORY))
    claude_plugin(
        "install", "helpdeskly@tostadero-norte", "--config", f"folder={REPOSITORY}"
    )
    calls = [
        {
            "type": "tool_use",
            "id": f"toolu_{name}",
            "name": f"{TOOL_PREFIX}{name}",
            "input": LUCIA_1042 if shop_tool.input_schema["properties"] else {},
        }
        for name, shop_tool in SERVED_TOOLS.items()
    ]
    fake_api.reply(
        claude_response(calls, stop_reason="tool_use"),
        claude_response([{"type": "text", "text": "Here is the draft."}]),
    )
    options = ClaudeAgentOptions(
        cwd=tmp_path,
        setting_sources=["user"],
        permission_mode="default",
        env={**AGENT_ENVIRONMENT, **database, "ENABLE_TOOL_SEARCH": "false"},
    )

    async def draft():
        prompt = "/helpdeskly:answer-customer Where is my order 1042?"
        async for _ in query(prompt=prompt, options=options):
            pass

    asyncio.run(draft())

    asked, answered = fake_api.requests
    assert "Draft an email for the person who asked you" in json.dumps(asked)
    results = [
        block
        for message in answered["messages"]
        if isinstance(message["content"], list)
        for block in message["content"]
        if block["type"] == "tool_result"
    ]
    assert len(results) == len(SERVED_TOOLS)
    assert not any(result.get("is_error") for result in results)
    assert "NLX0428193" in json.dumps(results)