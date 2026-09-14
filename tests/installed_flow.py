"""Installed CLI journey; actual gateway, tools, Tailcat and a local model fixture."""

import concurrent.futures
from contextlib import contextmanager
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import secrets
import base64
import subprocess
import sys
import tempfile
import threading
import time
import yaml

repo, plugin, helper, region = sys.argv[1:]
root = Path(tempfile.mkdtemp(prefix="hermes-link-installed-"))
processes = []
release_reply = threading.Event()
release_reply.set()
reply_waiting = threading.Event()
two_waiting = threading.Event()
blocked = []
work = root / "worker-workspace"
work.mkdir()
(work / "run_suite.py").write_text(
    "from pathlib import Path\np=Path('executions')\nn=int(p.read_text()) if p.exists() else 0\np.write_text(str(n+1))\nprint('LINK-OK')\n"
)


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        q = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        tools = {t["function"]["name"] for t in q.get("tools", [])}
        messages = q.get("messages", [])
        last = messages[-1] if messages else {}
        if (
            q.get("model") == "fixture-worker"
            and last.get("role") == "tool"
            and not release_reply.is_set()
        ):
            blocked.append(True)
            if len(blocked) >= 2:
                two_waiting.set()
            reply_waiting.set()
            assert release_reply.wait(40), "test provider release deadline"
        with (root / "provider-calls.jsonl").open("a") as f:
            f.write(
                json.dumps(
                    {
                        "tools": sorted(tools),
                        "last_role": last.get("role"),
                        "model": q.get("model"),
                        "user_turns": sum(m.get("role") == "user" for m in messages),
                    }
                )
                + "\n"
            )
        tool = None
        args = {}
        if last.get("role") != "tool":
            if q.get("model") == "fixture-alice" and (
                "a2a_call" in tools or "tool_call" in tools
            ):
                args = {
                    "agent": "spark",
                    "message": "Run the configured test suite once and summarize.",
                }
                tool = "a2a_call"
                if tool not in tools:
                    tool = "tool_call"
                    args = {"name": "a2a_call", "arguments": args}
            elif "terminal" in tools:
                tool = "terminal"
                args = {"command": "python3 run_suite.py"}
        message = {"role": "assistant", "content": "LINK-OK"}
        if tool:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "fixture-call",
                        "type": "function",
                        "function": {"name": tool, "arguments": json.dumps(args)},
                    }
                ],
            }
        obj = {
            "id": "fixture",
            "object": "chat.completion",
            "created": 1,
            "model": "fixture",
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if tool else "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        }
        self.send_response(200)
        if q.get("stream"):
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            delta = dict(message)
            delta.pop("role", None)
            if tool:
                delta["tool_calls"][0]["index"] = 0
            self.wfile.write(
                (
                    "data: "
                    + json.dumps(
                        {
                            "id": "fixture",
                            "choices": [
                                {"index": 0, "delta": delta, "finish_reason": None}
                            ],
                        }
                    )
                    + "\n\n"
                ).encode()
            )
            self.wfile.write(
                (
                    "data: "
                    + json.dumps(
                        {
                            "id": "fixture",
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {},
                                    "finish_reason": "tool_calls" if tool else "stop",
                                }
                            ],
                        }
                    )
                    + "\n\ndata: [DONE]\n\n"
                ).encode()
            )
        else:
            body = json.dumps(obj).encode()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
threading.Thread(target=provider.serve_forever, daemon=True).start()


def env(name):
    h = root / name
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(root / "home"),
        "HERMES_HOME": str(h),
        "PYTHONUNBUFFERED": "1",
        "TS_DEBUG_ALWAYS_USE_DERP": "true",
        "GORACE": "log_path=" + str(root / "helper-race") + " halt_on_error=1",
        "IN_TS_TEST": "true",
        "HERMES_QUIET": "1",
    }


def cli(name, *args, input=None, ok=True, timeout=45):
    r = subprocess.run(
        [sys.executable, "-m", "hermes_cli.main", *args],
        env=env(name),
        cwd=root,
        input=input,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )
    if ok and r.returncode:
        raise AssertionError(f"CLI {' '.join(args)} failed: {r.stdout}\n{r.stderr}")
    return r


def result(r):
    # Ignore non-secret startup banner if the host CLI emits one.
    lines = r.stdout.splitlines()
    for line in reversed(lines):
        if line.startswith("{"):
            return json.loads(line)
    raise AssertionError("No JSON result: " + r.stdout + r.stderr)


def start(name):
    log = open(root / (name + "-gateway.log"), "a")
    p = subprocess.Popen(
        [sys.executable, str(Path(__file__).with_name("fault_gateway.py"))],
        env=env(name),
        cwd=root,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    processes.append(p)
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        if p.poll() is not None:
            raise AssertionError(
                "Gateway exited: "
                + (root / (name + "-gateway.log")).read_text()[-12000:]
            )
        runtime_file = root / name / "plugin-data/tailcat-link/runtime.json"
        if runtime_file.exists():
            if json.loads(runtime_file.read_text()).get("pid") == p.pid:
                return p
        time.sleep(0.1)
    raise AssertionError(
        "Gateway not ready: " + (root / (name + "-gateway.log")).read_text()[-12000:]
    )


def stop(p):
    p.send_signal(signal.SIGTERM)
    try:
        p.wait(timeout=15)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()
        raise AssertionError("gateway failed to shut down")


def until(predicate, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("condition deadline exceeded")


@contextmanager
def release_on_exit():
    try:
        yield
    finally:
        release_reply.set()


def peer_http(name, method="GetTask", params=None, path="/", cached=None):
    from dotenv import dotenv_values
    from urllib.parse import urlsplit

    cfg = (
        cached
        if cached is not None
        else yaml.safe_load((root / name / "config.yaml").read_text())["a2a_agents"][
            "spark"
        ]
    )
    token = dotenv_values(root / name / ".env")[cfg["auth"]["token"][2:-1]]
    u = urlsplit(cfg["url"])
    c = http.client.HTTPConnection(u.hostname, u.port, timeout=115)
    c.request(
        "POST",
        u.path + path,
        json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        ),
        {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    r = c.getresponse()
    body = r.read()
    c.close()
    return r.status, json.loads(body)


def task(name, context=""):
    return peer_http(
        name,
        "SendMessage",
        {
            "message": {
                "role": "user",
                "contextId": context,
                "parts": [{"kind": "text", "text": "Run the test suite once."}],
            }
        },
    )


def helper_pid(owner):
    children = set()
    for path in Path(f"/proc/{owner.pid}/task").glob("*/children"):
        try:
            children.update(path.read_text().split())
        except FileNotFoundError:
            pass
    found = [
        int(pid)
        for pid in children
        if Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[0]
        == os.fsencode(helper)
    ]
    assert len(found) == 1, "expected exactly one owned helper"
    return found[0]


class PrivateHelper:
    def __init__(self):
        self.p = subprocess.Popen(
            [helper],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env("raw"),
            text=True,
        )
        processes.append(self.p)

    def call(self, op, **values):
        self.p.stdin.write(json.dumps(dict(v=1, op=op, **values)) + "\n")
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def close(self):
        self.p.stdin.close()
        self.p.wait(timeout=8)


def deadline_expired(signum, frame):
    raise TimeoutError("installed fixture exceeded its 18-minute deadline")


signal.signal(signal.SIGALRM, deadline_expired)
signal.alarm(1080)

try:
    # The Python environment must have this exact core installed. No development
    # import path is inherited or added; all commands run outside both checkouts.
    check = subprocess.run(
        [sys.executable, "-c", "import hermes_cli;print(hermes_cli.__file__)"],
        env=env("check"),
        cwd=root,
        text=True,
        capture_output=True,
        check=True,
    )
    assert Path(check.stdout.strip()).resolve().parent.parent == Path(repo).resolve()
    for name in ("worker", "alice", "bob"):
        h = root / name
        h.mkdir()
        config = {
            "model": {
                "provider": "custom",
                "base_url": f"http://127.0.0.1:{provider.server_port}/v1",
                "default": "fixture-" + name,
            },
            "terminal": {
                "backend": "local",
                "cwd": str(work if name == "worker" else root),
            },
            "agent": {"max_turns": 4},
        }
        (h / "config.yaml").write_text(yaml.safe_dump(config))
        (h / ".env").write_text("OPENAI_API_KEY=" + secrets.token_urlsafe(24) + "\n")
        (h / ".env").chmod(0o600)
        cli(name, "plugins", "install", "file://" + plugin, "--enable")
        tracked = (
            subprocess.check_output(["git", "-C", plugin, "ls-files", "-z"])
            .decode()
            .split("\0")
        )
        for relative in filter(None, tracked):
            assert (h / "plugins" / "tailcat-link" / relative).read_bytes() == (
                Path(plugin) / relative
            ).read_bytes(), relative
        cli(name, "link", "--help")
        cmd = ["link", "setup", "--helper", helper, "--region-file", region, "--json"]
        if name == "worker":
            cmd.append("--receive")
        assert result(cli(name, *cmd))["configured"]
        assert result(cli(name, *cmd))["configured"]  # idempotent setup
    worker = start("worker")
    alice = start("alice")
    bob = start("bob")
    invite = result(cli("worker", "link", "invite", "--json"))["invitation"]
    joined = result(
        cli(
            "alice",
            "link",
            "join",
            "--name",
            "spark",
            "--stdin",
            "--json",
            input=invite + "\n",
        )
    )
    assert joined["state"] == "trusted", joined
    invite2 = result(cli("worker", "link", "invite", "--json"))["invitation"]
    assert (
        result(
            cli(
                "bob",
                "link",
                "join",
                "--name",
                "spark",
                "--stdin",
                "--json",
                input=invite2 + "\n",
            )
        )["state"]
        == "trusted"
    )
    assert (
        cli(
            "bob",
            "link",
            "join",
            "--name",
            "replay",
            "--stdin",
            input=invite + "\n",
            ok=False,
        ).returncode
        != 0
    )
    assert (
        result(cli("alice", "link", "status", "spark", "--json"))["peers"][0]["a2a"]
        == "ready"
    )
    cli("alice", "tools", "enable", "a2a", "--platform", "cli")
    # Existing tool dispatch in a regular Hermes session, not a handwritten peer config.
    chat = cli(
        "alice",
        "chat",
        "--query",
        "Ask spark to run its test suite and summarize.",
        timeout=140,
    )
    (root / "chat-output.txt").write_text(chat.stdout + chat.stderr)
    assert "LINK-OK" in chat.stdout, chat.stdout + chat.stderr
    assert (work / "executions").read_text() == "1"
    journal = result(cli("alice", "link", "tasks", "--json"))["submissions"][0]
    remote = journal["remote_id"]
    assert remote
    assert (
        result(cli("alice", "link", "task", journal["id"], "--json"))["execution"]
        == "remote-record-found"
    )
    own = peer_http("alice", params={"id": remote})[1]["result"]
    for method in (
        "GetTask",
        "CancelTask",
        "SubscribeToTask",
        "CreateTaskPushNotificationConfig",
        "SendStreamingMessage",
    ):
        denied = peer_http("bob", method, {"id": remote, "taskId": remote})
        assert denied[0] != 200 or "error" in denied[1], method
    for name in ("alice", "bob"):
        assert peer_http(name, "SubscribeToTask", {"id": remote})[0] != 200
        assert peer_http(name, "GetTask", {"id": remote, "tenant": "other"})[0] != 200
        assert peer_http(name, "GetTask", {"id": remote}, "/other-profile/")[0] != 200
    code, bobtask = task("bob", own["contextId"])
    assert code == 200 and "result" in bobtask
    bobtask = bobtask["result"].get("task", bobtask["result"])
    assert bobtask["id"] != remote
    # Public context IDs can match; the private gateway session must not.
    starts = [
        json.loads(l)["user_turns"]
        for l in (root / "provider-calls.jsonl").read_text().splitlines()
        if json.loads(l)["model"] == "fixture-worker"
        and json.loads(l)["last_role"] == "user"
        and json.loads(l)["tools"]
    ]
    assert len(starts) == 2 and starts[0] == starts[1], (
        "Bob continued Alice's inference history"
    )
    assert peer_http("bob", params={"id": bobtask["id"]})[1].get("result")
    listed = peer_http("bob", "ListTasks")[1]["result"]["tasks"]
    assert remote not in [t["id"] for t in listed]
    for legacy in ("fixture-legacy-empty", "fixture-legacy-missing"):
        for actor in ("alice", "bob"):
            for operation in ("GetTask", "CancelTask"):
                denied = peer_http(actor, operation, {"id": legacy})
                assert denied[0] != 200 or "error" in denied[1], (actor, operation)
        assert legacy not in [t["id"] for t in listed]
    assert (work / "executions").read_text() == "2"

    # Real pending enrollment: nominated key is NOT yet authorized. Wrong key
    # cannot ACK. A helper crash abandons it and leaves the consumed tombstone.
    pending = result(cli("worker", "link", "invite", "--json"))["invitation"]
    packet = json.loads(base64.urlsafe_b64decode(pending))
    raw = PrivateHelper()
    keys = raw.call("identity")["result"]
    proposal = {
        "v": 1,
        "direction": "controller-to-worker",
        "capability": packet["capability"],
        "public": keys["public"],
    }
    wrong = dict(proposal, capability=packet["capability"] + "invalid")
    assert not raw.call(
        "exchange",
        address=packet["address"],
        key=keys["key"],
        path="/enroll",
        body=wrong,
    )["ok"]
    # Redeem concurrently over TWO real Tailcat clients. Exactly one pending
    # reservation wins; this is not a state-store-only concurrency test.
    contender = PrivateHelper()
    other = contender.call("identity")["result"]
    other_proposal = dict(proposal, public=other["public"])
    with concurrent.futures.ThreadPoolExecutor() as executor:
        one = executor.submit(
            raw.call,
            "exchange",
            address=packet["address"],
            key=keys["key"],
            path="/enroll",
            body=proposal,
        )
        two = executor.submit(
            contender.call,
            "exchange",
            address=packet["address"],
            key=other["key"],
            path="/enroll",
            body=other_proposal,
        )
        responses = [one.result(timeout=25), two.result(timeout=25)]
    assert sum(bool(r["ok"]) for r in responses) == 1
    if responses[0]["ok"]:
        grant = responses[0]["result"]
        contender.close()
    else:
        raw.close()
        raw = contender
        keys = other
        grant = responses[1]["result"]
    wrongkey = raw.call("identity")["result"]
    assert not raw.call(
        "exchange",
        address=grant["address"],
        key=wrongkey["key"],
        token=grant["token"],
        path="/ack",
        body={"token": grant["token"]},
    )["ok"]
    local_key = secrets.token_urlsafe(24)
    local = raw.call(
        "forward",
        id="pending",
        address=grant["address"],
        key=keys["key"],
        token=grant["token"],
        local_token=local_key,
    )["result"]["url"]
    from urllib.parse import urlsplit

    u = urlsplit(local)
    c = http.client.HTTPConnection(u.hostname, u.port, timeout=10)
    c.request(
        "GET",
        "/.well-known/agent-card.json",
        headers={"Authorization": "Bearer " + local_key},
    )
    r = c.getresponse()
    r.read()
    assert r.status != 200
    c.close()
    old = helper_pid(worker)
    os.kill(old, signal.SIGKILL)
    until(
        lambda: (
            result(cli("worker", "link", "list", "--json"))["peers"][-1:] is not None
            and any(
                p["name"] == "peer-" + grant["id"][:12] and p["state"] == "revoked"
                for p in result(cli("worker", "link", "list", "--json"))["peers"]
            )
        )
    )
    raw.close()
    until(
        lambda: (
            result(cli("alice", "link", "status", "spark", "--json"))["peers"][0]["a2a"]
            == "ready"
        )
    )

    until(
        lambda: (
            result(cli("bob", "link", "status", "spark", "--json"))["peers"][0]["a2a"]
            == "ready"
        )
    )
    # Acceptance happened and the workspace side effect ran, but the caller's
    # helper dies before the remote task ID arrives. No transport is mocked.
    reply_waiting.clear()
    release_reply.clear()
    blocked.clear()
    two_waiting.clear()
    with concurrent.futures.ThreadPoolExecutor() as executor, release_on_exit():
        future = executor.submit(task, "alice")
        assert reply_waiting.wait(15), (
            "worker did not reach post-execution reply boundary"
        )
        assert (work / "executions").read_text() == "3"
        second = executor.submit(task, "alice")
        assert two_waiting.wait(15), "second bounded task did not reach reply boundary"
        assert (work / "executions").read_text() == "4"
        rejected = task("alice")
        assert rejected[0] != 200 or "error" in rejected[1]
        assert (work / "executions").read_text() == "4"
        assert peer_http("bob", params={"id": bobtask["id"]})[1].get("result")
        os.kill(helper_pid(alice), signal.SIGKILL)
        response = future.result(timeout=15)
        assert "error" in response[1]
        assert "error" in second.result(timeout=15)[1]
        release_reply.set()
    assert (
        result(cli("alice", "link", "tasks", "--json"))["submissions"][0]["state"]
        == "unknown"
    )
    until(
        lambda: (
            result(cli("alice", "link", "status", "spark", "--json"))["peers"][0]["a2a"]
            == "ready"
        )
    )
    assert (work / "executions").read_text() == "4"
    stop(alice)
    stop(worker)
    worker = start("worker")
    alice = start("alice")
    assert task("alice")[0] != 200, "unknown outcome silently resubmitted after restart"
    assert (work / "executions").read_text() == "4"
    for submission in result(cli("alice", "link", "tasks", "--json"))["submissions"]:
        if submission["state"] == "unknown":
            cli("alice", "link", "acknowledge", submission["id"], "--json")
    assert (
        result(cli("alice", "link", "status", "spark", "--json"))["peers"][0]["a2a"]
        == "ready"
    )
    peers = result(cli("worker", "link", "list", "--json"))["peers"]
    until(
        lambda: (
            result(cli("bob", "link", "status", "spark", "--json"))["peers"][0]["a2a"]
            == "ready"
        )
    )
    first_packet = json.loads(base64.urlsafe_b64decode(invite))
    revoked = "peer-" + first_packet["capability"].split(".")[0][:12]
    reply_waiting.clear()
    release_reply.clear()
    with concurrent.futures.ThreadPoolExecutor() as executor, release_on_exit():
        running = executor.submit(task, "alice")
        assert reply_waiting.wait(15)
        assert (work / "executions").read_text() == "5"
        revocation = result(cli("worker", "link", "revoke", revoked, "--json"))
        assert (
            revocation["state"] == "revoked"
            and "may continue" in revocation["running_work"]
        )
        assert "error" in running.result(timeout=15)[1]
        release_reply.set()
    states = [
        result(cli(n, "link", "status", "spark", "--json"))["peers"][0]["a2a"]
        for n in ("alice", "bob")
    ]
    assert sorted(states) == ["ready", "unavailable"], states
    stop(worker)
    worker = start("worker")
    until(
        lambda: (
            result(cli("bob", "link", "status", "spark", "--json"))["peers"][0]["a2a"]
            == "ready"
        )
    )
    assert (
        result(cli("alice", "link", "status", "spark", "--json"))["peers"][0]["a2a"]
        == "unavailable"
    )
    assert (
        result(cli("bob", "link", "status", "spark", "--json"))["peers"][0]["a2a"]
        == "ready"
    )
    from closeout_cases import run as closeout

    closeout(globals())
    for name, owner in (("alice", alice), ("bob", bob), ("worker", worker)):
        pid = helper_pid(owner)
        assert result(cli(name, "link", "disable", "--json"))["enabled"] is False
        assert result(cli(name, "link", "disable", "--json"))["enabled"] is False
        until(lambda: not Path(f"/proc/{pid}").exists())
        until(
            lambda: not (root / name / "plugin-data/tailcat-link/runtime.json").exists()
        )
        assert owner.poll() is None, "link disable terminated the entire gateway"
        assert not yaml.safe_load((root / name / "config.yaml").read_text()).get(
            "a2a_agents"
        )
    assert not list(root.glob("helper-race.*")), (
        "helper race detector reported a failure"
    )
    print(
        "PASS: packaged native plugin install/setup, gateway lifecycle, two enrollments, replay/concurrent redemption, forwarded ownership, pending/wrong-key denial, task limits, ambiguous submission without replay, active revocation, helper/gateway recovery, journal and disable. Initial named chat task executed exactly once."
    )
    print("Evidence directory:", root)
finally:
    release_reply.set()
    for p in processes:
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=15)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
    provider.shutdown()
    provider.server_close()
