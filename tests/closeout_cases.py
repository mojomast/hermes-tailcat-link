"""Finite closeout matrix, called only by the installed distribution fixture."""

import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import sqlite3
import threading


def run(g):
    root, cli, result, start, stop, until = (
        g[k] for k in ("root", "cli", "result", "start", "stop", "until")
    )
    completed = []

    def helper_terminated(pid):
        try:
            return Path(f"/proc/{pid}/stat").read_text().split()[2] == "Z"
        except FileNotFoundError:
            return True

    def arm(name, spec):
        for f in ("fixture-hit", "fixture-release", "fixture-arm.json"):
            (root / name / f).unlink(missing_ok=True)
        temp = root / name / "fixture-arm.tmp"
        temp.write_text(json.dumps(spec))
        temp.chmod(0o600)
        temp.replace(root / name / "fixture-arm.json")

    def hit(name):
        until(lambda: (root / name / "fixture-hit").exists(), seconds=25)

    def release(name):
        (root / name / "fixture-release").touch()

    def restart(name):
        p = g[name]
        if p.poll() is None:
            stop(p)
        g[name] = start(name)

    def invite():
        encoded = result(cli("worker", "link", "invite", "--json"))["invitation"]
        packet = json.loads(base64.urlsafe_b64decode(encoded))
        return encoded, packet["capability"].split(".")[0]

    def rows(name):
        return result(cli(name, "link", "list", "--json"))["peers"]

    def revoke(name, alias):
        assert (
            result(cli(name, "link", "revoke", alias, "--json"))["state"] == "revoked"
        )

    def database(name):
        path = root / name / "plugin-data/tailcat-link/enrollment.db"
        assert path.is_file()
        return sqlite3.connect(path)

    def assert_revoked(ident, alias):
        incoming = "peer-" + ident[:12]
        for name, local in (("worker", incoming), ("bob", alias)):
            found = [p for p in rows(name) if p["name"] == local]
            if found:
                revoke(name, local)
                assert (
                    next(p for p in rows(name) if p["name"] == local)["state"]
                    == "revoked"
                )

    # Explicitly cover durable consumption; pending metadata before/after secret
    # issuance; listener/response; both activation commits; client persistence
    # and ACK response loss. Crashes inside a SQLite transaction are equivalent
    # to the pre-commit side, because the real store uses FULL + rollback.
    stages = [
        ("worker", "enroll", "self.store.redeem(", {}),
        ("worker", "enroll", "keys = self.helper.call(", {}),
        ("worker", "record", "secret_set(ref,", {}),
        ("worker", "record", "return self.peer(name)", {}),
        ("worker", "enroll", "return {", {"ack": False}),
        ("worker", "enroll", "self.store.activate(", {"ack": True}),
        ("worker", "enroll", 'self.state(p["name"], "trusted")', {"ack": True}),
        ("worker", "enroll", "self.auth_table()", {"ack": True}),
        ("worker", "enroll", 'return {"ready": True}', {"ack": True}),
        ("bob", "join", "p = self.record(", {}),
        ("bob", "record", "secret_set(ref,", {}),
        ("bob", "record", "return self.peer(name)", {}),
        ("bob", "join", "self.forward(p)", {}),
        ("bob", "join", "self.helper.call(", {}),
        ("bob", "join", 'self.state(name, "trusted")', {}),
        ("bob", "join", "return {", {}),
    ]
    for index, (owner, function, line, where) in enumerate(stages):
        encoded, ident = invite()
        alias = f"cut{index}"
        spec = dict(function=function, line=line, where=where)
        if owner == "bob" and function == "join" and line == "self.helper.call(":
            spec["nonnull"] = ["p"]
        if owner == "bob" and function == "join" and line == "return {":
            spec["nonnull"] = ["p"]
        owned_helper = g["helper_pid"](g[owner])
        arm(owner, spec)
        with ThreadPoolExecutor() as pool:
            future = pool.submit(
                cli,
                "bob",
                "link",
                "join",
                "--name",
                alias,
                "--stdin",
                "--json",
                input=encoded + "\n",
                ok=False,
                timeout=80,
            )
            hit(owner)
            assert g[owner].wait(timeout=10) == 91
            future.result(timeout=45)
        until(lambda: helper_terminated(owned_helper), seconds=30)
        # Recover both identities. Each peer already has a persistent identity;
        # there is no re-enrollment and no invitation replay during recovery.
        restart("worker")
        restart("bob")
        with database("worker") as db:
            state = db.execute(
                "SELECT state FROM invitations WHERE id=?", (ident,)
            ).fetchone()[0]
            assert state != "issued" or index == 0
        if index not in (7, 8, 14, 15):
            matching = [p for p in rows("worker") if p["name"] == "peer-" + ident[:12]]
            assert not matching or matching[0]["state"] != "trusted", (
                "premature activation",
                index,
            )
        assert_revoked(ident, alias)
        # A retained pending or activated record can be denied offline too.
        for name, local in (("worker", "peer-" + ident[:12]), ("bob", alias)):
            matches = [p for p in rows(name) if p["name"] == local]
            assert not matches or matches[0]["state"] == "revoked"
        completed.append(f"enrollment-{index}")

    # Linearization orderings through actual ACK connections and native revoke.
    for ordering in ("revoke-first", "ack-first", "concurrent"):
        encoded, ident = invite()
        alias = "race-" + ordering
        owner = "worker" if ordering == "ack-first" else "bob"
        spec = (
            dict(
                function="enroll",
                line='return {"ready": True}',
                where={"ack": True},
                action="pause",
            )
            if owner == "worker"
            else dict(
                function="join", line="self.helper.call(", nonnull=["p"], action="pause"
            )
        )
        owned_helper = g["helper_pid"](g[owner])
        arm(owner, spec)
        with ThreadPoolExecutor() as pool:
            join = pool.submit(
                cli,
                "bob",
                "link",
                "join",
                "--name",
                alias,
                "--stdin",
                "--json",
                input=encoded + "\n",
                ok=False,
                timeout=80,
            )
            try:
                hit(owner)
                incoming = "peer-" + ident[:12]
                if ordering == "revoke-first":
                    revoke("worker", incoming)
                    release(owner)
                elif ordering == "ack-first":
                    pending = pool.submit(revoke, "worker", incoming)
                    release(owner)
                    pending.result(timeout=45)
                else:
                    barrier = threading.Barrier(2)

                    def deny():
                        barrier.wait()
                        revoke("worker", incoming)

                    pending = pool.submit(deny)
                    barrier.wait()
                    release(owner)
                    pending.result(timeout=45)
                join.result(timeout=45)
            finally:
                release(owner)
        assert_revoked(ident, alias)
        restart("worker")
        restart("bob")
        assert (
            next(p for p in rows("worker") if p["name"] == incoming)["state"]
            == "revoked"
        )
        completed.append(ordering)
        until(lambda: helper_terminated(owned_helper), seconds=30)

    # Losing the caller before/after the remote ID is persisted must never
    # manufacture a remote outcome or replay execution.
    for stage, line in [
        ("before-id", "reply = json.loads(body)"),
        ("after-id", "return status, hdr, body"),
    ]:
        until(
            lambda: (
                result(cli("bob", "link", "status", "spark", "--json"))["peers"][0][
                    "a2a"
                ]
                == "ready"
            )
        )
        before = int((g["work"] / "executions").read_text())
        arm(
            "bob",
            dict(
                function="route",
                line=line,
                where={"kind": "peer"},
                nonnull=["submission"],
            ),
        )
        with ThreadPoolExecutor() as pool:
            future = pool.submit(g["task"], "bob")
            hit("bob")
            assert g["bob"].wait(timeout=10) == 91
            try:
                future.result(timeout=45)
            except (OSError, ValueError):
                pass
        restart("bob")
        assert int((g["work"] / "executions").read_text()) == before + 1
        entry = result(cli("bob", "link", "tasks", "--json"))["submissions"][0]
        assert entry["state"] == ("unknown" if stage == "before-id" else "answered")
        assert bool(entry["remote_id"]) == (stage == "after-id")
        if stage == "before-id":
            denied = g["task"]("bob")
            assert denied[0] != 200 or "error" in denied[1]
            assert int((g["work"] / "executions").read_text()) == before + 1
            acknowledged = result(
                cli("bob", "link", "acknowledge", entry["id"], "--json")
            )
            assert acknowledged["outcome"] == "unknown"
            assert int((g["work"] / "executions").read_text()) == before + 1
        else:
            remote = entry["remote_id"]
        completed.append(stage)

    # Stall a REAL forwarded GetTask response, kill only its owned helper, and
    # prove safe polling recovery without a new SendMessage.
    before = int((g["work"] / "executions").read_text())
    arm(
        "worker",
        dict(
            function="route",
            line="return status, hdr, body",
            where={"kind": "incoming"},
            rpc_method="GetTask",
            action="pause",
        ),
    )
    with ThreadPoolExecutor() as pool:
        future = pool.submit(g["peer_http"], "bob", "GetTask", {"id": remote})
        try:
            hit("worker")
            os.kill(g["helper_pid"](g["bob"]), signal.SIGKILL)
            try:
                future.result(timeout=35)
            except (OSError, ValueError):
                pass
        finally:
            release("worker")
    until(
        lambda: (
            result(cli("bob", "link", "status", "spark", "--json"))["peers"][0]["a2a"]
            == "ready"
        ),
        seconds=35,
    )
    assert "result" in g["peer_http"]("bob", "GetTask", {"id": remote})[1]
    assert int((g["work"] / "executions").read_text()) == before
    completed.append("poll-helper-crash")

    # Keep the helper/facade alive at close's first boundary. A client using a
    # cached, still-authentic URL/token must nevertheless fail AFTER disable.
    cached = g["yaml"].safe_load((root / "bob/config.yaml").read_text())["a2a_agents"][
        "spark"
    ]
    before = int((g["work"] / "executions").read_text())
    arm("bob", dict(function="close", line="if self.helper:", action="pause"))
    try:
        assert result(cli("bob", "link", "disable", "--json"))["enabled"] is False
        hit("bob")
        denied = g["peer_http"](
            "bob",
            "SendMessage",
            {
                "message": {
                    "role": "user",
                    "parts": [{"kind": "text", "text": "Run the test suite once."}],
                }
            },
            cached=cached,
        )
        assert denied[0] != 200 or "error" in denied[1]
        assert int((g["work"] / "executions").read_text()) == before
    finally:
        release("bob")
    stop(g["bob"])
    cli(
        "bob",
        "link",
        "setup",
        "--helper",
        g["helper"],
        "--region-file",
        g["region"],
        "--json",
    )
    g["bob"] = start("bob")
    completed.append("disable-cached-authorization")

    # Offline deny requires an absent local owner, persists locally, and must
    # not be represented as successful remote cleanup or task cancellation.
    stop(g["bob"])
    value = result(cli("bob", "link", "revoke", "spark", "--json"))
    assert value["state"] == "revoked"
    g["bob"] = start("bob")
    assert next(p for p in rows("bob") if p["name"] == "spark")["state"] == "revoked"
    assert g["alice"].poll() is None and g["worker"].poll() is None
    completed.append("offline-deny")
    (root / "closeout-boundaries.json").write_text(json.dumps(completed, indent=2))
    print("PASS: closeout boundaries", len(completed))
