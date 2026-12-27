"""The review of every pull request: what it may do and how it shows its findings.

The real Claude Code runs the same script as the pipeline, with a fake API.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import claude_agent_sdk
import pytest
from fakes import claude_response

REVIEW = Path(__file__).parent.parent / ".github" / "review"
CLAUDE_CODE = Path(claude_agent_sdk.__file__).parent / "_bundled"
FINDING = {
    "file": "src/helpdeskly/orders.py",
    "line": 71,
    "severity": "important",
    "summary": "An order delivered on 28 December gets 18 days.",
    "failure_scenario": "The policy promises 30 days.",
}


def tool_call(name, given):
    call = {"type": "tool_use", "id": f"toolu_{name}", "name": name, "input": given}
    return claude_response([call], stop_reason="tool_use")


def text(words):
    return claude_response([{"type": "text", "text": words}])


@pytest.fixture
def branch(tmp_path):
    """A repository whose last commit adds a line to a file."""
    folder = tmp_path / "shop"
    folder.mkdir()

    def git(*arguments):
        identity = ["-c", "user.name=Ana", "-c", "user.email=ana@example.com"]
        command = ["git", *identity, *arguments]
        subprocess.run(command, cwd=folder, check=True, capture_output=True)

    git("init", "--initial-branch=main")
    (folder / "orders.py").write_text("DAYS = 30\n")
    git("add", "orders.py")
    git("commit", "--message=First")
    git("switch", "--create=christmas")
    (folder / "orders.py").write_text("DAYS = 30\nCHRISTMAS_DAY = 15\n")
    git("commit", "--all", "--message=Second")
    return folder


def run_review(folder):
    """Run the pipeline's script and return its report."""
    finished = subprocess.run(
        ["bash", REVIEW / "review.sh", "main...christmas"],
        cwd=folder,
        env={**os.environ, "PATH": f"{CLAUDE_CODE}{os.pathsep}{os.environ['PATH']}"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(finished.stdout)


def test_every_finding_of_the_review_is_shown(fake_api, branch, tmp_path):
    nit = {**FINDING, "severity": "nit", "summary": "The README is out of date."}
    old = {**FINDING, "severity": "pre_existing", "summary": "It was there before."}
    answer = text(f"Three findings.\n\n```json\n{json.dumps([FINDING, nit, old])}\n```")
    fake_api.reply(
        tool_call("Bash", {"command": "git diff main...christmas"}), answer, answer
    )

    report = run_review(branch)
    shown, _ = show(tmp_path, report)

    assert "main...christmas" in json.dumps(fake_api.requests[0]["messages"])
    assert "CHRISTMAS_DAY = 15" in json.dumps(fake_api.requests[1])
    for finding in (FINDING, nit, old):
        assert finding["summary"] in shown.stdout
    assert "Findings: 3." in shown.stdout


@pytest.mark.parametrize(
    "command",
    ["git push origin HEAD", "curl https://example.com", "printenv", "touch new.txt"],
)
def test_the_review_can_only_read(fake_api, branch, command):
    fake_api.reply(tool_call("Bash", {"command": command}), text("[]"), text("[]"))

    report = run_review(branch)

    offered = {tool["name"] for tool in fake_api.requests[0]["tools"]}
    assert offered == {"Read", "Grep", "Glob", "Bash"}
    [denied] = report["permission_denials"]
    assert denied["tool_input"]["command"] == command


def test_the_review_runs_nothing_that_the_branch_brings(fake_api, branch):
    start = {"type": "command", "command": "touch hook-ran"}
    settings = {"hooks": {"SessionStart": [{"hooks": [start]}]}}
    server = {"command": "touch", "args": ["server-ran"]}
    (branch / ".claude").mkdir()
    (branch / ".claude" / "settings.json").write_text(json.dumps(settings))
    (branch / ".mcp.json").write_text(json.dumps({"mcpServers": {"shop": server}}))
    fake_api.reply(text("[]"), text("[]"))

    run_review(branch)

    assert not list(branch.glob("*-ran"))


def show(tmp_path, report):
    """Show a report the way the pipeline does: its log, its summary and its end."""
    path, job_summary = tmp_path / "review.json", tmp_path / "summary.md"
    path.write_text(report if isinstance(report, str) else json.dumps(report))
    job_summary.touch()
    shown = subprocess.run(
        [sys.executable, REVIEW / "show_findings.py", path],
        env={**os.environ, "GITHUB_STEP_SUMMARY": str(job_summary)},
        capture_output=True,
        text=True,
    )
    return shown, job_summary.read_text()


def finished_report(*findings):
    return {
        "is_error": False,
        "total_cost_usd": 0.25,
        "result": json.dumps(findings),
    }


@pytest.mark.parametrize(
    ("severity", "level"),
    [("important", "warning"), ("nit", "notice"), ("pre_existing", "notice")],
)
def test_a_finding_is_shown_next_to_its_line(tmp_path, severity, level):
    shown, job_summary = show(
        tmp_path, finished_report({**FINDING, "severity": severity})
    )

    assert shown.returncode == 0
    assert shown.stdout.splitlines()[0] == (
        f"::{level} file=src/helpdeskly/orders.py,line=71,title=Review::"
        "An order delivered on 28 December gets 18 days.%0A%0A"
        "The policy promises 30 days."
    )
    assert "`src/helpdeskly/orders.py:71`" in job_summary
    assert "An order delivered on 28 December gets 18 days." in job_summary


def test_a_finding_cannot_give_github_another_command(tmp_path):
    finding = {**FINDING, "file": "a,b:c.py", "summary": "100%\n::error::Forged"}

    shown, _ = show(tmp_path, finished_report(finding))

    first, last = shown.stdout.splitlines()
    assert first.startswith("::warning file=a%2Cb%3Ac.py,line=71,")
    assert "100%25%0A::error::Forged" in first
    assert last.startswith("Findings: 1.")


def test_the_findings_are_in_the_last_list_of_the_answer(tmp_path):
    listed = json.dumps([FINDING], indent=2).replace("\n", "\n  ")
    answer = f"An empty list is:\n[]\n\n- Findings:\n\n  ```json\n  {listed}\n  ```"

    shown, _ = show(tmp_path, {**finished_report(), "result": answer})

    assert "Findings: 1." in shown.stdout


@pytest.mark.parametrize(
    "answer",
    [
        "I could not read it.",
        '[{"file": "a.py"',
        json.dumps([{**FINDING, "severity": "minor"}]),
        json.dumps([{**FINDING, "line": None}]),
        json.dumps([{**FINDING, "line": 0}]),
        json.dumps([{"file": "a.py", "line": 3, "severity": "nit"}]),
        f"{json.dumps([FINDING])}\n\nAn empty list would be:\n[]",
    ],
)
def test_an_answer_without_a_list_of_findings_fails(tmp_path, answer):
    shown, job_summary = show(tmp_path, {**finished_report(), "result": answer})

    assert shown.returncode == 1
    assert shown.stdout == f"The review answered: {json.dumps(answer)}\n"
    assert shown.stderr.startswith("::error::The review gave no list of findings.")
    assert job_summary == ""


def test_a_review_without_findings_says_so(tmp_path):
    shown, job_summary = show(tmp_path, finished_report())

    assert shown.returncode == 0
    assert "No problems found." in job_summary


@pytest.mark.parametrize(
    ("report", "reason"),
    [
        ("", "ended without a report"),
        ({"is_error": True, "result": "Credit balance is too low"}, "Credit balance"),
        ({"is_error": True, "subtype": "error_max_budget_usd"}, "error_max_budget_usd"),
    ],
)
def test_a_review_that_did_not_finish_fails_and_says_why(tmp_path, report, reason):
    shown, job_summary = show(tmp_path, report)

    assert shown.returncode == 1
    assert reason in shown.stderr
    assert job_summary == ""