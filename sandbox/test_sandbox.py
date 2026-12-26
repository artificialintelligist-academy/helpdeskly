"""Check from inside the sandbox what a program can reach there.

These tests need Docker and the internet, so they are not among the ones that
`uv run pytest` runs. Run them with `uv run pytest sandbox`.
"""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
# A project of their own, so they never touch the shop's database.
COMPOSE = ("docker", "compose", "--project-name", "helpdeskly-sandbox-test")
KEYS = {
    "ANTHROPIC_API_KEY": "made-up-anthropic-key",
    "STRIPE_API_KEY": "made-up-stripe-key",
    "STRIPE_CHECKOUT_KEY": "made-up-checkout-key",
}
OPEN_URL = """
import sys, urllib.error, urllib.request
try:
    print(urllib.request.urlopen(sys.argv[1], timeout=20).status)
except urllib.error.HTTPError as error:
    print(error.code)
except OSError as error:
    print(error)
"""


def compose(*args):
    return subprocess.run(
        [*COMPOSE, *args],
        cwd=ROOT,
        env={**os.environ, **KEYS},
        capture_output=True,
        text=True,
    )


@pytest.fixture(scope="module", autouse=True)
def sandbox():
    """Build the image and start the proxy once, and leave nothing behind."""
    try:
        for step in (["build"], ["up", "--detach", "--wait", "proxy"]):
            result = compose(*step)
            assert result.returncode == 0, result.stderr
        yield
    finally:
        compose("down", "--volumes")


def in_sandbox(code, *args):
    """Run Python code where Helpdeskly runs, and return what it prints."""
    result = compose(
        "run", "--rm", "-T", "--entrypoint", "python", "helpdeskly", "-c", code, *args
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_helpdeskly_works_in_the_sandbox():
    result = compose("run", "--rm", "-T", "helpdeskly", "seed")

    assert result.stdout == "Added 5 test orders to /data/helpdeskly.db.\n"


def test_it_does_not_run_as_root():
    assert in_sandbox("import os; print(os.getuid())") == "10001"


def test_it_writes_only_its_data_and_temporary_files():
    code = (
        "import os; print(*[path for path in "
        "('/', '/app', '/etc', '/home', '/data', '/tmp') if os.access(path, os.W_OK)])"
    )

    assert in_sandbox(code) == "/data /tmp"


def test_it_gets_only_the_keys_it_needs():
    code = "import os; print(*sorted(name for name in os.environ if 'KEY' in name))"

    assert in_sandbox(code) == "ANTHROPIC_API_KEY STRIPE_API_KEY"


@pytest.mark.parametrize(
    "url", ["https://api.anthropic.com/v1/models", "https://api.stripe.com/v1/charges"]
)
def test_it_reaches_the_services_it_calls(url):
    # Without a key, the service itself answers 401.
    assert in_sandbox(OPEN_URL, url) == "401"


def test_the_proxy_refuses_any_other_site():
    answer = in_sandbox(OPEN_URL, "https://example.com")

    assert "Tunnel connection failed: 403 Forbidden" in answer


def test_nothing_gets_out_without_the_proxy():
    code = f"import os; del os.environ['HTTPS_PROXY']\n{OPEN_URL}"

    answer = in_sandbox(code, "https://1.1.1.1")

    assert "Network is unreachable" in answer