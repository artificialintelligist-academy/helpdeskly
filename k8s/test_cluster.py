"""Check the walls of Helpdeskly inside a real Kubernetes cluster.

These tests make a cluster of their own with kind and delete it at the end.
They need Docker, kind, kubectl and the internet, so they are not among the ones
that `uv run pytest` runs. Run them with `uv run pytest k8s`.
"""

import base64
import json
import re
import subprocess
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
# A cluster of their own, so they never touch the one with the shop's database.
CLUSTER = "helpdeskly-test"
# Where the visitors knock: the machine of the cluster, in Docker's network.
ENTRANCE = f"http://{CLUSTER}-control-plane:30800"
KEYS = {
    "ANTHROPIC_API_KEY": "made-up-anthropic-key",
    "STRIPE_API_KEY": "made-up-stripe-key",
}
SEND_MESSAGES = """
import sys, urllib.error, urllib.request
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
        answers.append(urllib.request.urlopen(message, timeout=20).status)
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


@pytest.fixture(scope="module")
def cluster(tmp_path_factory):
    """Put Helpdeskly in a new cluster once, and leave nothing behind."""
    folder = tmp_path_factory.mktemp("cluster")
    config = (ROOT / "k8s/kind.yaml").read_text()
    # Docker picks a free port, so it never clashes with the shop's.
    config, changes = re.subn(r"hostPort: \d+", "hostPort: 0", config)
    assert changes == 1
    (folder / "kind.yaml").write_text(config)
    with pytest.MonkeyPatch.context() as patch:
        # kubectl talks only to this cluster, whatever the computer's default is.
        patch.setenv("KUBECONFIG", str(folder / "kubeconfig"))
        try:
            run("docker", "build", "--tag", "helpdeskly", ".")
            kind = ("kind", "create", "cluster", "--name", CLUSTER)
            run(*kind, "--config", str(folder / "kind.yaml"), "--wait", "120s")
            run("kind", "load", "docker-image", "helpdeskly", "--name", CLUSTER)
            kubectl("apply", "--filename", "k8s/namespace.yaml")
            # Quotes, and an old key in the terminal, as somebody may have them.
            env_file = [f'{name}="{key}"\n' for name, key in KEYS.items()]
            (folder / ".env").write_text("".join(env_file))
            for name in KEYS:
                patch.setenv(name, "an-old-key")
            run("sh", str(ROOT / "k8s/keys.sh"), cwd=folder)
            kubectl("apply", "--kustomize", ".")
            wait_until_ready()
            yield
        finally:
            run("kind", "delete", "cluster", "--name", CLUSTER)


def in_sandbox(code, *args):
    """Run Python code where Helpdeskly runs, and return what it prints."""
    return kubectl("exec", "web-0", "--", "python", "-c", code, *args).strip()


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
def page_of(service, port):
    """Open a page that has no way in, as README.md says, and give its address."""
    command = ["kubectl", "--namespace", "helpdeskly", "port-forward"]
    with subprocess.Popen(
        [*command, f"service/{service}", f":{port}"], stdout=subprocess.PIPE, text=True
    ) as process:
        try:
            # Forwarding from 127.0.0.1:54321 -> 16686
            yield "http://" + process.stdout.readline().split()[2]
        finally:
            process.terminate()


def test_the_images_are_the_ones_of_docker_compose():
    images = {
        name: set(re.findall(r"sha256:\w{64}", (ROOT / name).read_text()))
        for name in ("compose.yaml", "kustomization.yaml")
    }

    assert images["kustomization.yaml"] == images["compose.yaml"]


def test_the_cluster_gets_no_keys_when_one_is_missing(tmp_path):
    (tmp_path / ".env").write_text("ANTHROPIC_API_KEY=made-up\nSTRIPE_API_KEY=\n")
    result = subprocess.run(
        ["sh", str(ROOT / "k8s/keys.sh")], cwd=tmp_path, capture_output=True, text=True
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
def test_the_sandbox_reaches_only_the_gateway_and_the_relay():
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
def test_a_new_pod_finds_the_same_database():
    seed = ("exec", "web-0", "--", "helpdeskly", "seed")
    assert kubectl(*seed) == "Added 5 test orders to /data/helpdeskly.db.\n"

    kubectl("delete", "pod", "web-0")
    wait_until_ready()

    assert "already has orders" in kubectl(*seed)


@pytest.mark.usefixtures("cluster")
def test_the_team_sees_the_traces_and_gets_the_emails():
    code = """
from contextlib import closing
from helpdeskly import storage
from helpdeskly.handoffs import hand_off
from helpdeskly.tracing import open_tracer
with open_tracer() as tracer, tracer.start_as_current_span("reply"):
    pass
with closing(storage.connect()) as conn:
    hand_off(conn, "test", "lucia.martin@example.com", None, "Wants a gift box.")
"""
    in_sandbox(code)

    with page_of("jaeger", 16686) as jaeger:

        def services():
            url = f"{jaeger}/api/v3/services"
            with urllib.request.urlopen(url, timeout=20) as answer:
                return json.load(answer)["services"]

        # Jaeger saves what arrives every 0.2 seconds, and shows it after that.
        deadline = time.monotonic() + 20
        while "helpdeskly" not in services():
            assert time.monotonic() < deadline, "No trace reached Jaeger"
            time.sleep(0.1)

    # The numbers leave every 15 seconds, and Alertmanager waits for 30 more.
    with page_of("mailbox", 8025) as mailbox:
        deadline = time.monotonic() + 180
        while True:
            try:
                url = f"{mailbox}/view/latest.txt"
                with urllib.request.urlopen(url, timeout=5) as email:
                    text = email.read().decode()
                break
            except urllib.error.HTTPError:
                assert time.monotonic() < deadline, "The team got no email"
                time.sleep(1)

    assert "Questions without an answer: 1" in text