"""Check the walls of Helpdeskly inside a real Kubernetes cluster.

These tests make a cluster of their own with kind and delete it at the end.
They need Docker, kind, kubectl and the internet, so they are not among the ones
that `uv run pytest` runs. Run them with `uv run pytest deploy/tests/test_cluster.py`.
"""

import base64
import http.client
import json
import re
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent.parent
# A cluster of their own, so they never touch the one with the shop's database.
CLUSTER = "helpdeskly-test"
# Where the visitors knock: the machine of the cluster, in Docker's network.
MACHINE = f"{CLUSTER}-control-plane"
ENTRANCE = f"https://{MACHINE}:30443"
DOMAIN = "helpdeskly.localhost"
KEYS = {
    "ANTHROPIC_API_KEY": "made-up-anthropic-key",
    "STRIPE_API_KEY": "made-up-stripe-key",
}
SEND_MESSAGES = """
import ssl, sys, urllib.error, urllib.request
# This one only counts answers. Another test checks the certificate.
anybody = ssl._create_unverified_context()
url, times = sys.argv[1:]
answers = []
for _ in range(int(times)):
    # The page refuses an empty message, so none of these costs money.
    message = urllib.request.Request(
        url + "/api/messages",
        data=b'{"text": ""}',
        headers={"Content-Type": "application/json"},
    )
    try:
        answers.append(urllib.request.urlopen(message, timeout=20, context=anybody).status)
    except urllib.error.HTTPError as error:
        answers.append(error.code)
print(answers, flush=True)
# Stay, so nobody else gets this address, until the test says so.
sys.stdin.read()
"""


def run(*command, cwd=ROOT):
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def kubectl(*args):
    return run("kubectl", "--namespace", "helpdeskly", *args)


def wait_until_ready():
    for kind in ("deployment", "statefulset"):
        for name in kubectl("get", kind, "--output", "name").split():
            kubectl("rollout", "status", name, "--timeout=300s")


def connect(node_port):
    """Knock at a port of the entrance, from this computer."""
    place = run("docker", "port", MACHINE, str(node_port)).strip()
    host, port = place.split(":")
    return socket.create_connection((host, int(port)), timeout=20)


def certificate():
    """The certificate that a visitor gets, whoever signed it."""
    anybody = ssl.create_default_context()
    anybody.check_hostname = False
    anybody.verify_mode = ssl.CERT_NONE
    with (
        connect(30443) as knock,
        anybody.wrap_socket(knock, server_hostname=DOMAIN) as visit,
    ):
        return visit.getpeercert(binary_form=True)


def wait_for_the_certificate():
    """The entrance opens first and asks for its certificate after that."""
    deadline = time.monotonic() + 60
    while True:
        try:
            return certificate()
        except OSError:
            assert time.monotonic() < deadline, "The entrance got no certificate"
            time.sleep(1)


def answer_to(method, path, node_port, context=None):
    """What the entrance answers to a browser that opens a path of the shop."""
    browser = http.client.HTTPConnection(DOMAIN)
    browser.sock = connect(node_port)
    if context:
        browser.sock = context.wrap_socket(browser.sock, server_hostname=DOMAIN)
    try:
        browser.request(method, path)
        return browser.getresponse()
    finally:
        browser.close()


@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    """Put Helpdeskly in a new cluster once, and leave nothing behind."""
    folder = tmp_path_factory.mktemp("cluster")
    config = (ROOT / "deploy/kubernetes/kind.yaml").read_text()
    # Docker picks free ports, so they never clash with the shop's.
    config, changes = re.subn(r"hostPort: \d+", "hostPort: 0", config)
    assert changes == 2
    (folder / "kind.yaml").write_text(config)
    with pytest.MonkeyPatch.context() as patch:
        # kubectl talks only to this cluster, whatever the computer's default is.
        patch.setenv("KUBECONFIG", str(folder / "kubeconfig"))
        try:
            run("docker", "build", "--tag", "helpdeskly", ".")
            kind = ("kind", "create", "cluster", "--name", CLUSTER)
            run(*kind, "--config", str(folder / "kind.yaml"), "--wait", "120s")
            run("kind", "load", "docker-image", "helpdeskly", "--name", CLUSTER)
            kubectl("apply", "--filename", "deploy/kubernetes/namespace.yaml")
            # Quotes, and an old key in the terminal, as somebody may have them.
            env_file = [f'{name}="{key}"\n' for name, key in KEYS.items()]
            (folder / ".env").write_text("".join(env_file))
            for name in KEYS:
                patch.setenv(name, "an-old-key")
            run("sh", str(ROOT / "deploy/kubernetes/keys.sh"), cwd=folder)
            kubectl("apply", "--kustomize", "deploy")
            wait_until_ready()
            wait_for_the_certificate()
            yield
        finally:
            run("kind", "delete", "cluster", "--name", CLUSTER)


def in_sandbox(code, *args):
    """Run Python code where Helpdeskly runs, and return what it prints."""
    return kubectl("exec", "deployment/web", "--", "python", "-c", code, *args).strip()


@contextmanager
def visitor(messages):
    """Send messages from an address of its own, and give how each was answered."""
    container = ("docker", "run", "--rm", "--interactive", "--network", "kind")
    program = ("--entrypoint", "python", "helpdeskly", "-c", SEND_MESSAGES)
    with subprocess.Popen(
        [*container, *program, ENTRANCE, str(messages)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            yield json.loads(process.stdout.readline())
        finally:
            process.stdin.close()


@contextmanager
def page_of(target, port):
    """Open a page that has no way in, as README.md says, and give its address."""
    command = ["kubectl", "--namespace", "helpdeskly", "port-forward"]
    with subprocess.Popen(
        [*command, target, f":{port}"], stdout=subprocess.PIPE, text=True
    ) as process:
        try:
            # Forwarding from 127.0.0.1:54321 -> 16686
            yield process.stdout.readline().split()[2]
        finally:
            process.terminate()


def test_only_https_adds_images_to_the_ones_of_docker_compose():
    compose = set(re.findall(r"sha256:\w{64}", (ROOT / "compose.yaml").read_text()))
    images = (ROOT / "deploy/kustomization.yaml").read_text().split("\nimages:\n")[1]
    names = re.findall(r"- name: (.+)", images)
    cluster = dict(zip(names, re.findall(r"sha256:\w{64}", images), strict=True))

    assert compose <= set(cluster.values())
    others = {name for name, digest in cluster.items() if digest not in compose}
    assert others == {"nginx-acme", "pebble"}


def test_the_cluster_gets_no_keys_when_one_is_missing(tmp_path):
    (tmp_path / ".env").write_text("ANTHROPIC_API_KEY=made-up\nSTRIPE_API_KEY=\n")
    result = subprocess.run(
        ["sh", str(ROOT / "deploy/kubernetes/keys.sh")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "STRIPE_API_KEY" in result.stderr
    assert result.stdout == ""


@pytest.mark.usefixtures("cluster")
def test_the_cluster_gets_the_keys_of_the_env_file():
    secret = json.loads(kubectl("get", "secret", "keys", "--output", "json"))
    keys = {name: base64.b64decode(key) for name, key in secret["data"].items()}

    assert keys == {name: key.encode() for name, key in KEYS.items()}


@pytest.mark.usefixtures("cluster")
def test_the_namespace_refuses_a_pod_without_walls():
    result = subprocess.run(
        ["kubectl", "--namespace", "helpdeskly", "run", "loose", "--image=helpdeskly"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert 'violates PodSecurity "restricted' in result.stderr


@pytest.mark.usefixtures("cluster")
def test_the_database_has_its_own_passwords_and_they_never_change(tmp_path):
    def passwords():
        secret = json.loads(kubectl("get", "secret", "database", "--output", "json"))
        return secret["data"]

    before = passwords()
    env_file = "".join(f"{name}={key}\n" for name, key in KEYS.items())
    (tmp_path / ".env").write_text(env_file)

    run("sh", str(ROOT / "deploy/kubernetes/keys.sh"), cwd=tmp_path)

    assert passwords() == before
    assert len(set(before.values())) == 3
    assert {len(base64.b64decode(password)) for password in before.values()} == {64}


@pytest.mark.usefixtures("cluster")
def test_the_sandbox_reaches_only_the_gateway_the_relay_and_the_database():
    code = """
import json, os, socket
from concurrent.futures import ThreadPoolExecutor
def reaches(place):
    try:
        socket.create_connection(place, timeout=5).close()
        return True
    except OSError:
        return False
services = {
    name.removesuffix("_SERVICE_HOST").lower(): (host, os.environ[name[:-4] + "PORT"])
    for name, host in os.environ.items()
    if name.endswith("_SERVICE_HOST")
}
places = {**services, "dns": ("10.96.0.10", 53), "internet": ("1.1.1.1", 443)}
with ThreadPoolExecutor() as pool:
    print(json.dumps(dict(zip(places, pool.map(reaches, places.values())))))
"""

    assert json.loads(in_sandbox(code)) == {
        "alertmanager": False,
        "database": True,
        "dns": False,
        "entrance": False,
        "gateway": True,
        "internet": False,
        "jaeger": False,
        "kubernetes": False,
        "mailbox": False,
        "prometheus": False,
        "relay": True,
        "web": False,
    }


@pytest.mark.usefixtures("cluster")
def test_only_the_gateway_has_the_keys():
    code = """
import json, os, urllib.error, urllib.request
print(*sorted({value for name, value in os.environ.items() if "API_KEY" in name}))
try:
    url = os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages"
    urllib.request.urlopen(url, data=b"{}", timeout=20)
except urllib.error.HTTPError as error:
    print(json.load(error)["error"]["message"])
"""

    # The request has no key, but Anthropic got one: the made-up one.
    assert in_sandbox(code) == "kept-in-the-gateway\ninvalid x-api-key"


@pytest.mark.usefixtures("cluster")
def test_the_gateway_writes_the_keys_only_in_memory():
    look = ("grep", "/etc/nginx/conf.d", "/proc/mounts")
    mounts = kubectl("exec", "deployment/gateway", "--", *look)

    assert mounts.startswith("tmpfs /etc/nginx/conf.d tmpfs")


@pytest.mark.usefixtures("cluster")
def test_a_visitor_who_writes_too_much_does_not_stop_the_others():
    with visitor(messages=31) as too_many, visitor(messages=1) as one:
        assert too_many == [422] * 30 + [429]
        assert one == [422]


@pytest.mark.usefixtures("cluster")
def test_without_https_a_visitor_is_only_sent_to_https():
    answer = answer_to("GET", "/orders?page=2", 30080)

    assert answer.status == 301
    assert answer.headers["Location"] == f"https://{DOMAIN}/orders?page=2"


@pytest.mark.usefixtures("cluster")
def test_the_authority_signed_the_certificate_of_the_shop():
    # Pebble makes a new signature each time it starts, and shows it here.
    unknown = ssl._create_unverified_context()
    with page_of("deployment/entrance", 15000) as pebble:
        url = f"https://{pebble}/roots/0"
        with urllib.request.urlopen(url, timeout=20, context=unknown) as root:
            trust = ssl.create_default_context(cadata=root.read().decode())

    # It fails here if the certificate is of another domain or authority.
    answer = answer_to("GET", "/", 30443, trust)

    assert answer.status == 200
    assert answer.headers["Strict-Transport-Security"] == "max-age=31536000"


@pytest.mark.usefixtures("cluster")
def test_the_browser_sends_the_cookie_only_with_https():
    # Leaving a conversation changes the cookie too, and does not call Claude.
    anybody = ssl._create_unverified_context()
    answer = answer_to("DELETE", "/api/conversation", 30443, anybody)

    assert "Secure" in answer.headers["Set-Cookie"].split("; ")


@pytest.mark.usefixtures("cluster")
def test_a_new_entrance_has_the_same_certificate():
    before = certificate()

    kubectl("rollout", "restart", "deployment/entrance")
    wait_until_ready()

    assert wait_for_the_certificate() == before


@pytest.mark.usefixtures("cluster")
def test_a_new_version_of_the_page_starts_without_turning_anybody_away():
    anybody = ssl._create_unverified_context()
    both_are_new = threading.Event()

    def visit():
        """Open the page all the time until both copies are new."""
        answers = set()
        while not both_are_new.is_set():
            answer = answer_to("GET", "/api/conversation", 30443, anybody)
            answers.add(answer.status)
        return answers

    def pods():
        names = kubectl("get", "pods", "--selector", "app=web", "--output", "name")
        return set(names.split())

    old = pods()
    assert len(old) == 2
    # Only for an instant do customers still go to a copy that stops, so one
    # visitor alone may not find it.
    with ThreadPoolExecutor(12) as visitors:
        visits = [visitors.submit(visit) for _ in range(12)]
        try:
            kubectl("rollout", "restart", "deployment/web")
            kubectl("rollout", "status", "deployment/web", "--timeout=300s")
            # The old copies go on for a while after the new ones are ready.
            kubectl("wait", "--for=delete", *old, "--timeout=60s")
        finally:
            both_are_new.set()
    assert set().union(*(visit.result() for visit in visits)) == {200}
    assert len(pods()) == 2


@pytest.mark.usefixtures("cluster")
def test_the_teams_lookups_read_the_same_database():
    code = """
from helpdeskly.db import storage
with storage.open_database(storage.reader_url()) as db, db.connection() as conn:
    print(conn.execute("SELECT current_user AS me").fetchone()["me"])
"""

    assert in_sandbox(code) == "helpdeskly_reader"


@pytest.mark.usefixtures("cluster")
def test_new_pods_find_the_same_orders():
    seed = ("exec", "deployment/web", "--", "helpdeskly", "seed")
    assert kubectl(*seed) == "Added 5 test orders.\n"

    kubectl("delete", "pod", "database-0")
    kubectl("delete", "pod", "--selector", "app=web")
    wait_until_ready()

    assert "already has orders" in kubectl(*seed)


@pytest.mark.usefixtures("cluster")
def test_the_team_sees_the_traces_and_gets_the_emails():
    code = """
from helpdeskly.db import storage
from helpdeskly.shop.handoffs import hand_off
from helpdeskly.observability.tracing import open_tracer
with open_tracer() as tracer, tracer.start_as_current_span("reply"):
    pass
with storage.open_database() as db:
    hand_off(db, "test", "lucia.martin@example.com", None, "Wants a gift box.")
"""
    in_sandbox(code)

    with page_of("service/jaeger", 16686) as jaeger:

        def services():
            url = f"http://{jaeger}/api/v3/services"
            with urllib.request.urlopen(url, timeout=20) as answer:
                return json.load(answer)["services"]

        # Jaeger saves what arrives every 0.2 seconds, and shows it after that.
        deadline = time.monotonic() + 20
        while "helpdeskly" not in services():
            assert time.monotonic() < deadline, "No trace reached Jaeger"
            time.sleep(0.1)

    # The numbers leave every 15 seconds, and Alertmanager waits for 30 more.
    with page_of("service/mailbox", 8025) as mailbox:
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

    assert "Questions without an answer: 1" in text
