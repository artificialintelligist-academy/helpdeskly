"""Check from inside the sandbox what a program can reach there.

These tests need Docker and the internet, so they are not among the ones that
`uv run pytest` runs. Run them with `uv run pytest deploy/tests/test_sandbox.py`.
"""

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent.parent
# A project of their own, so they never touch the shop's database.
COMPOSE = ("docker", "compose", "--project-name", "helpdeskly-sandbox-test")
KEYS = {
    "ANTHROPIC_API_KEY": "made-up-anthropic-key",
    "STRIPE_API_KEY": "made-up-stripe-key",
    "STRIPE_CHECKOUT_KEY": "made-up-checkout-key",
}
# Docker picks free ports for the pages, so they never clash with the shop's.
PORTS = ("DATABASE", "WEB", "TRACES", "METRICS", "MAIL")
SETTINGS = {**KEYS, **{f"HELPDESKLY_{page}_PORT": "0" for page in PORTS}}
CALL = """
import sys, urllib.error, urllib.request
method, url = sys.argv[1:]
try:
    request = urllib.request.Request(url, method=method)
    print(urllib.request.urlopen(request, timeout=20).status)
except urllib.error.HTTPError as error:
    print(error.code)
except OSError as error:
    print(error)
"""


def compose(*args):
    return subprocess.run(
        [*COMPOSE, *args],
        cwd=ROOT,
        env={**os.environ, **SETTINGS},
        capture_output=True,
        text=True,
    )


@pytest.fixture(scope="module", autouse=True)
def sandbox():
    """Build the image and start the gateway once, and leave nothing behind."""
    try:
        for step in (["build"], ["up", "--detach", "--wait", "gateway"]):
            result = compose(*step)
            assert result.returncode == 0, result.stderr
        yield
    finally:
        compose("--profile", "web", "down", "--volumes")


def in_sandbox(code, *args):
    """Run Python code where Helpdeskly runs, and return what it prints."""
    result = compose(
        "run", "--rm", "-T", "--entrypoint", "python", "helpdeskly", "-c", code, *args
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_helpdeskly_works_in_the_sandbox():
    result = compose("run", "--rm", "-T", "helpdeskly", "seed")

    assert result.stdout == "Added 5 test orders.\n"


def test_the_teams_lookups_read_the_same_database():
    code = """
from helpdeskly.db import storage
with storage.open_database(storage.reader_url()) as db, db.connection() as conn:
    print(conn.execute("SELECT current_user AS me").fetchone()["me"])
"""

    assert in_sandbox(code) == "helpdeskly_reader"


def test_it_does_not_run_as_root():
    assert in_sandbox("import os; print(os.getuid())") == "10001"


def test_it_writes_only_temporary_files():
    code = (
        "import os; print(*[path for path in "
        "('/', '/app', '/etc', '/home', '/tmp') if os.access(path, os.W_OK)])"
    )

    assert in_sandbox(code) == "/tmp"


def test_no_program_in_it_can_read_a_key():
    code = (
        "import os; print(*sorted(f'{name}={value}' "
        "for name, value in os.environ.items() if 'KEY' in name))"
    )

    assert in_sandbox(code) == (
        "ANTHROPIC_API_KEY=kept-in-the-gateway STRIPE_API_KEY=kept-in-the-gateway"
    )


def test_the_gateway_adds_the_key_of_anthropic():
    code = """
import json, urllib.error, urllib.request
try:
    urllib.request.urlopen("http://gateway:8080/v1/messages", data=b"{}", timeout=20)
except urllib.error.HTTPError as error:
    print(json.load(error)["error"]["message"])
"""

    # The request has no key, but Anthropic got one: the made-up one.
    assert in_sandbox(code) == "invalid x-api-key"


def test_the_gateway_adds_the_key_of_stripe():
    code = """
import os, stripe
from helpdeskly.shop.payments import make_stripe_client
try:
    client = make_stripe_client(os.environ["STRIPE_API_KEY"])
    client.v1.payment_intents.retrieve("pi_1042")
except stripe.AuthenticationError as error:
    print(error.user_message)
"""

    # Stripe shows only the start and the end of the key it got.
    answer = in_sandbox(code)

    assert answer.startswith("Invalid API Key provided: made")
    assert answer.endswith("-key")


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("GET", "http://gateway:8080/v1/models"),
        ("GET", "http://gateway:8080/v1/files"),
        ("GET", "http://gateway:8080/v1/files/file_1042"),
        ("GET", "http://gateway:8081/v1/payment_intents"),
        ("POST", "http://gateway:8081/v1/payment_intents/pi_1042"),
        ("GET", "http://gateway:8081/v1/refunds"),
        ("GET", "http://gateway:8081/v1/refunds/../charges"),
        ("POST", "http://gateway:8081/v2/core/approval_requests/apreq_1042/cancel"),
    ],
)
def test_the_gateway_refuses_what_helpdeskly_never_asks_for(method, url):
    assert in_sandbox(CALL, method, url) == "403"


def test_nothing_gets_out_without_the_gateway():
    answer = in_sandbox(CALL, "GET", "https://1.1.1.1")

    assert "Network is unreachable" in answer


def test_the_checkout_pays_with_its_own_key():
    compose("run", "--rm", "-T", "helpdeskly", "seed")

    result = compose("run", "--rm", "-T", "checkout")

    assert result.returncode == 1
    assert "Stripe could not pay order 1042: " in result.stderr
    assert "Invalid API Key provided: made" in result.stderr


def test_the_chat_page_opens_through_the_entrance_which_has_no_key():
    result = compose("up", "--detach", "--wait", "entrance")
    assert result.returncode == 0, result.stderr
    address = compose("port", "entrance", "8000").stdout.strip()

    with urllib.request.urlopen(f"http://{address}", timeout=20) as page:
        assert "Tostadero Norte" in page.read().decode()

    assert address.startswith("127.0.0.1:")
    assert "made-up" not in compose("exec", "-T", "entrance", "env").stdout


def test_the_entrance_limits_the_messages_of_each_address():
    result = compose("up", "--detach", "--wait", "entrance")
    assert result.returncode == 0, result.stderr
    address = compose("port", "entrance", "8000").stdout.strip()

    def status(path, message=None):
        request = urllib.request.Request(
            f"http://{address}{path}",
            data=message,
            headers={"Content-Type": "application/json"},
        )
        try:
            return urllib.request.urlopen(request, timeout=20).status
        except urllib.error.HTTPError as error:
            return error.code

    # The page refuses an empty message, so none of these costs money.
    messages = [status("/api/messages", b'{"text": ""}') for _ in range(31)]

    assert messages == [422] * 30 + [429]
    assert status("/api/conversation") == 200


def test_the_traces_leave_the_sandbox_and_only_this_computer_sees_them():
    result = compose("up", "--detach", "--wait", "entrance")
    assert result.returncode == 0, result.stderr
    address = compose("port", "jaeger", "16686").stdout.strip()
    assert address.startswith("127.0.0.1:")

    code = """
import os
from helpdeskly.observability.tracing import ENDPOINT_VARIABLE, open_tracer
os.environ[ENDPOINT_VARIABLE] = "http://relay:4318"
with open_tracer() as tracer, tracer.start_as_current_span("reply"):
    pass
"""

    def services():
        try:
            url = f"http://{address}/api/v3/services"
            with urllib.request.urlopen(url, timeout=5) as answer:
                return json.load(answer)["services"]
        except OSError:
            return []

    # Jaeger may still be starting, and it loses what comes before it is ready.
    deadline = time.monotonic() + 60
    while "helpdeskly" not in services():
        assert time.monotonic() < deadline, "No trace reached Jaeger"
        in_sandbox(code)
        time.sleep(0.5)

    assert in_sandbox(CALL, "GET", "http://relay:4318/v1/traces") == "403"
    assert in_sandbox(CALL, "GET", "http://relay:4318/api/v3/services") == "403"
    assert in_sandbox(CALL, "GET", "http://relay:4318/v1/metrics") == "403"


def test_the_alerts_go_off_when_they_must_and_only_then():
    result = compose(
        *("run", "--rm", "-T", "--no-deps", "--entrypoint", "promtool"),
        # Its disk is read-only, except where it keeps the metrics.
        *("--env", "TMPDIR=/prometheus"),
        *(
            "--volume",
            f"{ROOT}/deploy/monitoring/alerts_test.yml:/etc/prometheus/test.yml:ro",
        ),
        *("prometheus", "test", "rules", "/etc/prometheus/test.yml"),
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_the_team_gets_an_email_when_customers_are_left_without_a_reply():
    result = compose("up", "--detach", "--wait", "entrance")
    assert result.returncode == 0, result.stderr
    page = compose("port", "entrance", "8000").stdout.strip()
    mailbox = compose("port", "mailbox", "8025").stdout.strip()
    assert mailbox.startswith("127.0.0.1:")
    assert compose("port", "prometheus", "9090").stdout.startswith("127.0.0.1:")

    # Anthropic refuses the made-up key, so this customer gets no reply.
    message = urllib.request.Request(
        f"http://{page}/api/messages",
        data=json.dumps({"text": "Do you ship to Portugal?"}).encode(),
        headers={"Content-Type": "application/json"},
    )
    assert urllib.request.urlopen(message, timeout=20).status == 202

    # The API is tried for half a minute, and the team is told a minute later.
    deadline = time.monotonic() + 180
    while True:
        try:
            url = f"http://{mailbox}/view/latest.txt"
            with urllib.request.urlopen(url, timeout=5) as email:
                text = email.read().decode()
            break
        except urllib.error.HTTPError:
            assert time.monotonic() < deadline, "The team got no email"
            time.sleep(1)

    assert "100% of the replies of the last 15 minutes failed" in text
    assert "Portugal" not in text


def test_what_shares_a_network_with_jaeger_cannot_use_the_keys():
    result = compose("up", "--detach", "--wait", "entrance")
    assert result.returncode == 0, result.stderr

    def call_from_the_monitoring_network(url):
        network = f"{COMPOSE[-1]}_monitoring"
        container = ["docker", "run", "--rm", "--network", network]
        program = ["--entrypoint", "python", "helpdeskly", "-c", CALL, "GET", url]
        return subprocess.run(
            [*container, *program], capture_output=True, text=True
        ).stdout.strip()

    assert call_from_the_monitoring_network("http://relay:4318") == "403"
    for port in (8080, 8081):
        answer = call_from_the_monitoring_network(f"http://gateway:{port}/v1/models")
        # Each system says in its own words that it cannot find the gateway.
        assert answer.startswith("<urlopen error")
