"""Gateway-owned link runtime. All remote task execution remains in Hermes A2A."""

import asyncio
import base64
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import os
import secrets
import threading
import time
import uuid
from urllib.parse import urlsplit

from .enrollment import EnrollmentStore, EnrollmentError, alias
from .support import (
    Helper,
    LinkError,
    compatible,
    configuration,
    config_update,
    home,
    secret_set,
    secret_get,
    secret_delete,
)

MAX_BODY = 1_048_576
METHODS = {
    "SendMessage",
    "message/send",
    "GetTask",
    "tasks/get",
    "ListTasks",
    "tasks/list",
    "CancelTask",
    "tasks/cancel",
}


def http_request(
    url,
    method="GET",
    data=None,
    token="",
    headers=None,
    admission=None,
    authorize=None,
    timeout=105,
):
    u = urlsplit(url)
    if u.scheme != "http" or u.hostname != "127.0.0.1" or u.username:
        raise LinkError("Non-local internal endpoint refused")
    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=timeout)
    hdr = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        **(headers or {}),
    }
    try:
        if admission:
            with admission:
                if authorize:
                    authorize()
                conn.request(method, u.path or "/", body=data, headers=hdr)
        else:
            conn.request(method, u.path or "/", body=data, headers=hdr)
        r = conn.getresponse()
        body = r.read(8 * MAX_BODY + 1)
        if len(body) > 8 * MAX_BODY or 300 <= r.status < 400:
            raise LinkError("Oversized response or redirect refused")
        return r.status, dict(r.getheaders()), body
    finally:
        conn.close()


class BoundedServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, *args, **kwargs):
        self.slots = threading.BoundedSemaphore(16)
        super().__init__(*args, **kwargs)

    def process_request(self, request, address):
        if not self.slots.acquire(False):
            request.close()
            return
        request.settimeout(110)
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()

    def handle_error(self, *args):
        pass  # never format secret-bearing request exceptions


class Service:
    def __init__(self, adapter):
        self.adapter = adapter
        self.cfg = configuration()
        self.lock = threading.RLock()
        self.store = EnrollmentStore()
        self.directory = self.store.directory
        self.stopped = threading.Event()
        self.forwarders = {}
        self.bootstrap = {}
        self.attempts = {}
        self.reservations = {}
        self.helper = None
        self.control = secret_get("LINK_CONTROL_TOKEN")
        if not self.control:
            raise LinkError("Run hermes link setup first")
        with self.store._db() as db:
            db.executescript("""
              CREATE TABLE IF NOT EXISTS connections (name TEXT PRIMARY KEY, id TEXT UNIQUE,
                direction TEXT, state TEXT, identity TEXT, secret_ref TEXT, created REAL);
              CREATE TABLE IF NOT EXISTS submissions (id TEXT PRIMARY KEY, peer TEXT,
                state TEXT, remote_id TEXT, created REAL);
              CREATE TABLE IF NOT EXISTS acknowledgments (submission TEXT PRIMARY KEY, acknowledged REAL);
            """)
        service = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.handle_link()

            def do_POST(self):
                self.handle_link()

            def handle_link(self):
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if (
                        length < 0
                        or length > MAX_BODY
                        or self.headers.get("Transfer-Encoding")
                    ):
                        self.send_error(413)
                        return
                    data = self.rfile.read(length)
                    status, headers, body = service.route(
                        self.path, self.command, self.headers, data
                    )
                except Exception as exc:
                    import logging, traceback

                    frames = traceback.extract_tb(exc.__traceback__)
                    location = frames[-1] if frames else None
                    logging.getLogger(__name__).warning(
                        "Link request refused: %s at %s:%s",
                        type(exc).__name__,
                        location.name if location else "unknown",
                        location.lineno if location else 0,
                    )
                    reason = (
                        str(exc)
                        if isinstance(exc, (LinkError, EnrollmentError))
                        else "link request refused; check status"
                    )
                    status, headers, body = (
                        400,
                        {},
                        json.dumps({"error": reason}).encode(),
                    )
                try:
                    self.send_response(status)
                    self.send_header(
                        "Content-Type", headers.get("Content-Type", "application/json")
                    )
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (OSError, ValueError):
                    pass

        self.server = BoundedServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:" + str(self.server.server_port)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        try:
            # Crash recovery burns pending enrollments before exposing any receivers.
            for p in self.peers():
                if p["state"] == "pending" and (
                    p["direction"] == "inbound"
                    or not secret_get(p["secret_ref"])
                    or not secret_get("LINK_LOCAL_" + p["id"].upper())
                ):
                    self.revoke(p["name"])
            self.store.abandon_pending()
            with self.store._db() as db:
                db.execute(
                    "UPDATE submissions SET state='unknown' WHERE state='dispatching'"
                )
            # Retry interrupted revocation cleanup without restoring any grant.
            for p in self.peers():
                if p["state"] == "revoked":
                    self.revoke(p["name"])
            self.start_helper()
            runtime = {"url": self.url, "pid": os.getpid()}
            tmp = self.directory / "runtime.tmp"
            tmp.write_text(json.dumps(runtime))
            tmp.chmod(0o600)
            tmp.replace(self.directory / "runtime.json")
            self.monitor = threading.Thread(target=self.watch, daemon=True)
            self.monitor.start()
        except Exception:
            self.close()
            raise

    def peers(self):
        with self.store._db() as db:
            rows = db.execute(
                "SELECT name,id,direction,state,identity,secret_ref,created FROM connections ORDER BY name"
            ).fetchall()
        return [
            dict(
                zip(
                    (
                        "name",
                        "id",
                        "direction",
                        "state",
                        "identity",
                        "secret_ref",
                        "created",
                    ),
                    r,
                )
            )
            for r in rows
        ]

    def peer(self, name):
        found = next((p for p in self.peers() if p["name"] == name), None)
        if not found:
            raise LinkError("Unknown peer alias")
        return found

    def record(self, name, ident, direction, identity, sec):
        alias(name)
        if len(self.peers()) >= 32:
            raise LinkError("Peer limit reached")
        ref = "LINK_PEER_" + ident.upper()
        # Persist a pending record FIRST so crashes leave a cleanup obligation.
        with self.store._db() as db:
            db.execute(
                "INSERT INTO connections VALUES (?,?,?,'pending',?,?,?)",
                (name, ident, direction, identity, ref, time.time()),
            )
        secret_set(ref, json.dumps(sec, separators=(",", ":")))
        return self.peer(name)

    def material(self, p):
        raw = secret_get(p["secret_ref"])
        if not raw:
            raise LinkError("Peer secret unavailable; revoke and re-pair")
        return json.loads(raw)

    def state(self, name, state):
        with self.store._db() as db:
            db.execute("UPDATE connections SET state=? WHERE name=?", (state, name))

    def auth_table(self):
        entries = ["link-disabled:" + self.control]
        trusted = ["link-disabled"]
        for p in self.peers():
            if p["direction"] == "inbound" and p["state"] == "trusted":
                entries.append(p["name"] + ":" + self.material(p)["token"])
                trusted.append(p["name"])
        os.environ["A2A_PEER_TOKENS"] = ",".join(entries)
        os.environ["A2A_TRUSTED_PEERS"] = ",".join(trusted)

    def receive(self, p):
        s = self.material(p)
        return self.helper.call(
            "receive",
            id=p["id"],
            key=s["key"],
            psk=s["psk"],
            peer=p["identity"],
            region=self.cfg["region"],
            token=s["token"],
            target=self.url + "/incoming/" + p["name"],
            local_token=self.control,
        )["address"]

    def forward(self, p):
        s = self.material(p)
        self.forwarders[p["name"]] = self.helper.call(
            "forward",
            id=p["id"],
            key=s["key"],
            address=s["address"],
            token=s["token"],
            local_token=self.control,
        )["url"]

    def publish(self):
        peers = self.peers() if not self.stopped.is_set() else []

        def update(c):
            agents = c.setdefault("a2a_agents", {})
            for name in list(agents):
                if agents[name].get("link_owned") and not any(
                    p["name"] == name
                    and p["direction"] == "outbound"
                    and p["state"] in ("pending", "trusted")
                    for p in peers
                ):
                    agents.pop(name)
            for p in peers:
                if p["direction"] != "outbound" or p["state"] not in (
                    "pending",
                    "trusted",
                ):
                    continue
                current = agents.get(p["name"])
                if current and not current.get("link_owned"):
                    raise LinkError("A2A alias collision")
                # Local auth is a distinct scoped credential, not the remote bearer.
                ref = "LINK_LOCAL_" + p["id"].upper()
                agents[p["name"]] = {
                    "url": self.url + "/peer/" + p["name"],
                    "auth": {"type": "bearer", "token": "${" + ref + "}"},
                    "timeout": 110,
                    "link_owned": True,
                }

        config_update(update)

    def start_helper(self):
        compatible()  # gate restarts as well as initial receiving setup
        # No bootstrap survives a helper crash. Burn incomplete grants rather
        # than leaving persistent pending secrets or permitting delayed ACKs.
        for p in self.peers():
            if p["direction"] == "inbound" and p["state"] == "pending":
                self.revoke(p["name"])
        self.bootstrap.clear()
        self.attempts.clear()
        self.helper = Helper(self.cfg["helper"], self.cfg["helper_sha256"])
        self.forwarders = {}
        try:
            for p in self.peers():
                if p["state"] not in ("trusted", "pending"):
                    continue
                if p["direction"] == "inbound" and p["state"] == "trusted":
                    self.receive(p)
                elif p["direction"] == "outbound":
                    self.forward(p)
            self.auth_table()
            self.publish()
        except Exception:
            self.helper.close()
            raise

    def watch(self):
        failures = 0
        while not self.stopped.wait(1):
            with self.lock:
                for ident, inv in list(self.bootstrap.items()):
                    if time.time() >= inv["expires"]:
                        if self.helper and self.helper.proc.poll() is None:
                            try:
                                self.helper.call("close", id="invite-" + ident)
                            except LinkError:
                                pass
                        self.bootstrap.pop(ident, None)
                        self.attempts.pop(ident, None)
                for p in self.peers():
                    if (
                        p["direction"] == "inbound"
                        and p["state"] == "pending"
                        and time.time() - p["created"] > 300
                    ):
                        self.revoke(p["name"])
                if self.helper and self.helper.proc.poll() is None:
                    continue
                if failures >= 3:
                    continue
                failures += 1
            if self.stopped.wait(2**failures):
                return
            with self.lock:
                try:
                    if self.helper:
                        self.helper.close()
                    self.start_helper()
                except Exception as exc:
                    import logging

                    logging.getLogger(__name__).warning(
                        "Link helper recovery attempt %d failed (%s)",
                        failures,
                        type(exc).__name__,
                    )

    def close(self):
        self.stopped.set()
        if self.helper:
            self.helper.close()
        if hasattr(self, "server"):
            self.server.shutdown()
            self.server.server_close()
        path = self.directory / "runtime.json"
        try:
            if json.loads(path.read_text()).get("url") == self.url:
                path.unlink()
        except (OSError, ValueError):
            pass

    def invite(self, ttl):
        if not self.cfg.get("receive"):
            raise LinkError("This profile is controller-only; rerun setup --receive")
        compatible()
        if len(self.bootstrap) >= 8:
            raise LinkError("Invitation limit reached; wait for expiry or restart")
        capability = self.store.issue(ttl)
        ident = capability.split(".")[0]
        keys = self.helper.call("identity")
        address = self.helper.call(
            "receive",
            id="invite-" + ident,
            key=keys["key"],
            psk=keys["psk"],
            region=self.cfg["region"],
            enrollment=True,
            ttl=ttl,
            target=self.url + "/bootstrap/" + ident,
            local_token=self.control,
        )["address"]
        self.bootstrap[ident] = {"expires": time.time() + ttl}
        packet = {
            "v": 1,
            "direction": "controller-to-worker",
            "address": address,
            "capability": capability,
            "expires": time.time() + ttl,
        }
        return {
            "invitation": base64.urlsafe_b64encode(
                json.dumps(packet).encode()
            ).decode(),
            "direction": "This worker grants this controller task access only. No reciprocal access.",
        }

    def enroll(self, ident, identity, body, ack=False):
        if self.stopped.is_set():
            raise LinkError("Link is disabled")
        invitation = self.bootstrap.get(ident)
        if not invitation or time.time() >= invitation["expires"]:
            raise LinkError("Invitation expired")
        count = self.attempts.get(ident, 0) + 1
        self.attempts[ident] = count
        if count > 16:
            raise LinkError("Enrollment attempt limit reached")
        if ack:
            p = self.peer("peer-" + ident[:12])
            s = self.material(p)
            if (
                p["identity"] != identity
                or p["state"] not in ("pending", "trusted")
                or not hmac.compare_digest(s["token"], str(body.get("token", "")))
            ):
                raise LinkError("Enrollment acknowledgment refused")
            if p["state"] == "pending":
                self.store.activate(ident, p["secret_ref"])
                self.state(p["name"], "trusted")
                self.auth_table()
            return {"ready": True}
        if body.get("v") != 1 or body.get("direction") != "controller-to-worker":
            raise LinkError("Invalid enrollment version/direction")
        capability = str(body.get("capability", ""))
        if capability.split(".")[0] != ident:
            raise LinkError("Invitation mismatch")
        name = "peer-" + ident[:12]
        # Nomination is NOT authorization. The dedicated key-restricted ACK
        # connection must prove possession before this pending grant is trusted.
        identity = body.get("public", "")
        self.store.redeem(capability, name, identity)
        keys = self.helper.call("identity")
        token = secrets.token_urlsafe(32)
        p = self.record(name, ident, "inbound", identity, {**keys, "token": token})
        address = self.receive(p)
        return {
            "v": 1,
            "id": ident,
            "address": address,
            "token": token,
            "server_identity": keys["public"],
            "direction": "controller-to-worker",
        }

    def join(self, name, invitation):
        alias(name)
        if any(p["name"] == name for p in self.peers()):
            raise LinkError("Alias already exists; choose a new alias")
        from hermes_cli.config import load_config

        if name in load_config().get("a2a_agents", {}):
            raise LinkError("A2A alias collision")
        if len(invitation) > 16384:
            raise LinkError("Invitation too large")
        try:
            packet = json.loads(base64.urlsafe_b64decode(invitation))
        except Exception:
            raise LinkError("Invalid invitation") from None
        if (
            packet.get("v") != 1
            or packet.get("direction") != "controller-to-worker"
            or not 0 < float(packet.get("expires", 0)) - time.time() <= 905
        ):
            raise LinkError("Invitation invalid or expired")
        keys = self.helper.call("identity")
        grant = self.helper.call(
            "exchange",
            address=packet["address"],
            key=keys["key"],
            path="/enroll",
            body={
                "v": 1,
                "direction": "controller-to-worker",
                "capability": packet["capability"],
                "public": keys["public"],
            },
        )
        # Tailcat pins bootstrap identity cryptographically; dedicated task address
        # comes only through that channel, never a caller-supplied Agent Card.
        if grant.get("v") != 1 or grant.get("direction") != "controller-to-worker":
            raise LinkError("Invalid enrollment response")
        ident = grant["id"]
        if (
            not isinstance(ident, str)
            or len(ident) != 32
            or any(c not in "0123456789abcdef" for c in ident)
        ):
            raise LinkError("Invalid enrollment identifier")
        p = self.record(
            name,
            ident,
            "outbound",
            grant["server_identity"],
            {
                "key": keys["key"],
                "token": grant["token"],
                "address": grant["address"],
                "bootstrap": packet["address"],
            },
        )
        secret_set("LINK_LOCAL_" + ident.upper(), secrets.token_urlsafe(32))
        self.forward(p)
        self.publish()
        # The remote is not activated until the controller record is durable.
        try:
            self.helper.call(
                "exchange",
                address=grant["address"],
                key=keys["key"],
                path="/ack",
                token=grant["token"],
                body={"token": grant["token"]},
            )
        except LinkError:
            return {
                "name": name,
                "state": "pending",
                "message": "Acknowledgment outcome unknown; status can verify access. Do not redeem again.",
            }
        self.state(name, "trusted")
        return {
            "name": name,
            "state": "trusted",
            "direction": "outbound",
            "message": "Peer saved; enable the existing a2a toolset for the next session.",
        }

    def revoke(self, name):
        p = self.peer(name)
        self.state(
            name, "revoked"
        )  # durable local deny before transport/secret cleanup
        if p["direction"] == "inbound":
            self.store.revoke(name)
        self.auth_table()
        if self.helper:
            try:
                self.helper.call("close", id=p["id"])
            except LinkError:
                pass  # dead helper cannot grant access; restart excludes tombstone
        self.forwarders.pop(name, None)
        secret_delete(p["secret_ref"])
        secret_delete("LINK_LOCAL_" + p["id"].upper())
        self.publish()
        return {
            "name": name,
            "state": "revoked",
            "remote_cleanup": "outstanding; revoke the corresponding peer on the other device",
            "running_work": "may continue; no execution cancellation claimed",
        }

    def status(self, name=None):
        alive = bool(self.helper and self.helper.proc.poll() is None)
        paths = self.helper.call("status") if alive else {}
        rows = []
        for p in self.peers():
            if name and p["name"] != name:
                continue
            row = {k: p[k] for k in ("name", "direction", "state", "identity")}
            row.update(
                helper="ready" if alive else "unavailable",
                transport=paths.get(p["id"], "unavailable"),
                authentication="unknown",
                a2a="unknown",
            )
            if (
                name
                and alive
                and p["direction"] == "outbound"
                and p["state"] in ("pending", "trusted")
            ):
                try:
                    code, _, _ = http_request(
                        self.forwarders[p["name"]] + "/.well-known/agent-card.json",
                        token=self.control,
                        timeout=3,
                    )
                    if code == 200:
                        row.update(authentication="ready", a2a="ready")
                        if p["state"] == "pending":
                            self.state(p["name"], "trusted")
                            row["state"] = "trusted"
                    else:
                        row.update(authentication="refused", a2a="unavailable")
                except Exception:
                    row.update(a2a="unavailable")
            rows.append(row)
        if name and not rows:
            raise LinkError("Unknown peer")
        return {"enabled": not self.stopped.is_set(), "peers": rows}

    def outbound_admitted(self, name):
        # Called under the same lock as local revoke/disable immediately before
        # emitting bytes, including when a client retained a cached alias URL.
        if self.stopped.is_set() or self.peer(name)["state"] not in (
            "pending",
            "trusted",
        ):
            raise LinkError("Peer access revoked or link disabled")

    def admitted(self, name, submission=False):
        """Run under admission lock immediately before sending local HTTP bytes.

        Revocation commits under this same lock. Work sent before that cutoff
        may continue; no request is admitted after the durable deny.
        """
        if self.stopped.is_set():
            raise LinkError("Link is disabled")
        p = self.peer(name)
        if p["state"] != "trusted":
            raise LinkError("Peer access revoked or pending")
        if submission:
            from plugins.platforms.a2a import protocol

            active = sum(
                self.adapter.tasks.list(peer=name, state=s, with_total=True)[2]
                for s in (
                    protocol.STATE_SUBMITTED,
                    protocol.STATE_WORKING,
                    protocol.STATE_INPUT_REQUIRED,
                )
            )
            if (
                max(active, self.reservations.get(name, 0)) >= 2
                or sum(self.reservations.values()) >= 8
            ):
                raise LinkError(
                    "Task concurrency limit reached; retry only after inspecting existing work"
                )
            self.reservations[name] = self.reservations.get(name, 0) + 1

    def inspect_submission(self, ident):
        with self.store._db() as db:
            row = db.execute(
                "SELECT peer,state,remote_id FROM submissions WHERE id=?", (ident,)
            ).fetchone()
        if not row:
            raise LinkError("Unknown local submission identifier")
        name, state, remote = row
        result = {
            "id": ident,
            "peer": name,
            "submission": state,
            "remote_id": remote,
            "execution": "unknown",
        }
        if not remote:
            return result
        p = self.peer(name)
        if p["state"] != "trusted":
            return result
        try:
            code, _, body = http_request(
                self.forwarders[name] + "/",
                "POST",
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "GetTask",
                        "params": {"id": remote},
                    }
                ).encode(),
                self.control,
            )
            reply = json.loads(body)
            if code == 200 and "result" in reply:
                result.update(
                    remote_task=reply["result"], execution="remote-record-found"
                )
        except Exception:
            pass
        return result

    def route(self, path, method, headers, data):
        if self.stopped.is_set():
            raise LinkError("Link is disabled")

        def result(x):
            return 200, {}, json.dumps(x).encode()

        local = hmac.compare_digest(headers.get("X-Link-Control", ""), self.control)
        if path == "/control" and local and method == "POST":
            body = json.loads(data)
            with self.lock:
                op = body.get("op")
                if op == "invite":
                    return result(self.invite(int(body.get("ttl", 300))))
                if op == "join":
                    return result(self.join(body["name"], body["invitation"]))
                if op == "status":
                    return result(self.status(body.get("name")))
                if op == "revoke":
                    return result(self.revoke(body["name"]))
                if op == "disable":
                    self.stopped.set()
                    self.publish()
                    asyncio.run_coroutine_threadsafe(
                        self.adapter.disconnect(), self.adapter._loop
                    )
                    return result({"enabled": False})
                if op == "tasks":
                    with self.store._db() as db:
                        rows = db.execute(
                            "SELECT id,peer,state,remote_id FROM submissions ORDER BY created DESC LIMIT 100"
                        ).fetchall()
                    return result(
                        {
                            "submissions": [
                                dict(zip(("id", "peer", "state", "remote_id"), r))
                                for r in rows
                            ]
                        }
                    )
                if op == "task":
                    return result(self.inspect_submission(body["id"]))
                if op == "acknowledge":
                    with self.store._db() as db:
                        if not db.execute(
                            "SELECT 1 FROM submissions WHERE id=? AND state='unknown'",
                            (body["id"],),
                        ).fetchone():
                            raise LinkError(
                                "Only an unknown submission can be acknowledged"
                            )
                        db.execute(
                            "INSERT OR IGNORE INTO acknowledgments VALUES (?,?)",
                            (body["id"], time.time()),
                        )
                    return result(
                        {
                            "id": body["id"],
                            "outcome": "unknown",
                            "future_submissions": "operator-authorized; no task was replayed",
                        }
                    )
            raise LinkError("Unknown control operation")
        parts = path.split("/")
        if len(parts) < 4:
            raise LinkError("Unknown route")
        kind, name = parts[1:3]
        suffix = "/" + "/".join(parts[3:])
        if kind == "bootstrap" and local and method == "POST" and suffix == "/enroll":
            with self.lock:
                return result(self.enroll(name, "", json.loads(data)))
        if kind == "incoming" and local and method == "POST" and suffix == "/ack":
            with self.lock:
                p = self.peer(name)
                return result(
                    self.enroll(
                        p["id"],
                        headers.get("X-Link-Identity", ""),
                        json.loads(data),
                        True,
                    )
                )
        if suffix not in (
            "/",
            "/.well-known/agent-card.json",
            "/.well-known/agent.json",
        ):
            raise LinkError("Route refused")
        if kind == "incoming" and local:
            with self.lock:
                p = self.peer(name)
                s = self.material(p)
                if (
                    p["direction"] != "inbound"
                    or p["state"] != "trusted"
                    or headers.get("X-Link-Identity") != p["identity"]
                    or not hmac.compare_digest(
                        headers.get("Authorization", ""), "Bearer " + s["token"]
                    )
                ):
                    raise LinkError("Peer not authorized")
            submission = False
            if data:
                rpc = json.loads(data)
                if rpc.get("method") not in METHODS or (rpc.get("params") or {}).get(
                    "tenant"
                ):
                    raise LinkError("Operation or tenant refused")
                submission = rpc.get("method") in ("SendMessage", "message/send")
                if (rpc.get("params", {}).get("configuration") or {}).get(
                    "taskPushNotificationConfig"
                ):
                    raise LinkError("Push callbacks unsupported for linking")
            # Exactly this adapter's root endpoint; never follow a peer URL.
            reserved = False

            def admit():
                nonlocal reserved
                self.admitted(name, submission)
                reserved = submission

            try:
                status, hdr, body = http_request(
                    "http://127.0.0.1:" + str(self.adapter._httpd.server_port) + suffix,
                    method,
                    data,
                    s["token"],
                    admission=self.lock,
                    authorize=admit,
                )
                if method == "GET" and status == 200:
                    card = json.loads(body)
                    card.setdefault("capabilities", {}).update(
                        streaming=False, pushNotifications=False
                    )
                    body = json.dumps(card).encode()
                return status, hdr, body
            finally:
                if reserved:
                    with self.lock:
                        self.reservations[name] -= 1
        if kind == "peer":
            p = self.peer(name)
            if p["direction"] != "outbound" or p["state"] not in ("pending", "trusted"):
                raise LinkError("Peer unavailable")
            token = secret_get("LINK_LOCAL_" + p["id"].upper())
            if not token or not hmac.compare_digest(
                headers.get("Authorization", ""), "Bearer " + token
            ):
                raise LinkError("Local peer access denied")
            submission = None
            if data:
                rpc = json.loads(data)
                if rpc.get("method") not in METHODS:
                    raise LinkError("Operation unsupported; use polling")
                if rpc["method"] in ("SendMessage", "message/send"):
                    submission = uuid.uuid4().hex
                    with self.store._db() as db:
                        unresolved = db.execute(
                            "SELECT id FROM submissions WHERE peer=? AND state='unknown' AND id NOT IN (SELECT submission FROM acknowledgments) LIMIT 1",
                            (name,),
                        ).fetchone()
                        if unresolved:
                            raise LinkError(
                                "Unresolved submission outcome; no task sent. Operator must inspect hermes link tasks and explicitly acknowledge "
                                + unresolved[0]
                            )
                        if (
                            db.execute("SELECT count(*) FROM submissions").fetchone()[0]
                            >= 4096
                        ):
                            raise LinkError(
                                "Submission journal limit reached; archive before submitting more work"
                            )
                        db.execute(
                            "INSERT INTO submissions VALUES (?,?, 'dispatching',NULL,?)",
                            (submission, name, time.time()),
                        )
            try:
                status, hdr, body = http_request(
                    self.forwarders[name] + suffix,
                    method,
                    data,
                    self.control,
                    admission=self.lock,
                    authorize=lambda: self.outbound_admitted(name),
                )
                if method == "GET" and status == 200:
                    card = json.loads(body)
                    endpoint = self.url + "/peer/" + name + "/"
                    card["url"] = endpoint
                    for interface in card.get("supportedInterfaces", []):
                        interface["url"] = endpoint
                    card.setdefault("capabilities", {}).update(
                        streaming=False, pushNotifications=False
                    )
                    body = json.dumps(card).encode()
                if submission:
                    reply = json.loads(body)
                    payload = reply.get("result", {})
                    task = payload.get("task", payload)
                    with self.store._db() as db:
                        db.execute(
                            "UPDATE submissions SET state=?,remote_id=? WHERE id=?",
                            (
                                "answered"
                                if status == 200 and "result" in reply
                                else "unknown",
                                task.get("id"),
                                submission,
                            ),
                        )
                return status, hdr, body
            except Exception:
                if submission:
                    with self.store._db() as db:
                        db.execute(
                            "UPDATE submissions SET state='unknown' WHERE id=?",
                            (submission,),
                        )
                    return result(
                        {
                            "jsonrpc": "2.0",
                            "id": rpc.get("id"),
                            "error": {
                                "code": -32000,
                                "message": "Submission outcome unknown; not replayed. Inspect hermes link tasks: "
                                + submission,
                            },
                        }
                    )
                raise LinkError("Peer unavailable") from None
        raise LinkError("Request not authorized")


from plugins.platforms.a2a.adapter import A2AAdapter


class LinkAdapter(A2AAdapter):
    def __init__(self, config):
        compatible()
        if secret_get("A2A_BEARER_TOKEN") or secret_get("A2A_PEER_TOKENS"):
            raise LinkError(
                "Use a dedicated profile without another A2A receiver's credentials"
            )
        self._env = {
            k: os.environ.get(k)
            for k in (
                "A2A_PEER_TOKENS",
                "A2A_BEARER_TOKEN",
                "A2A_TRUSTED_PEERS",
                "A2A_HOST",
                "A2A_PORT",
            )
        }
        control = secret_get("LINK_CONTROL_TOKEN")
        if not control:
            raise LinkError("Run hermes link setup")
        os.environ.update(
            A2A_PEER_TOKENS="link-disabled:" + control,
            A2A_TRUSTED_PEERS="link-disabled",
            A2A_HOST="127.0.0.1",
            A2A_PORT="0",
        )
        os.environ.pop("A2A_BEARER_TOKEN", None)
        super().__init__(config)
        from gateway.config import Platform

        self.platform = Platform("link")
        self.service = None
        self._task_admission_lock = threading.Lock()

    def _prepare_task(self, params, peer, agent=None):
        # Count and create under one admission lock, not just an HTTP request
        # semaphore: a caller timeout must not free a still-working task slot.
        from plugins.platforms.a2a import protocol

        with self._task_admission_lock:
            with self.tasks._lock:
                active = [
                    r
                    for r in self.tasks._tasks.values()
                    if r["state"] not in protocol.TERMINAL_STATES
                ]
                full = (
                    len(active) >= 8 or sum(r.get("peer") == peer for r in active) >= 2
                )
            if full:
                ident = protocol.new_task_id()
                context = (
                    protocol.extract_context_id(params) or protocol.new_context_id()
                )
                rec = self.tasks.create(
                    ident, context, peer, *self._scope_for_agent(agent)
                )
                message = "Link active-task limit reached; task was not dispatched"
                self.tasks.complete(ident, protocol.STATE_REJECTED, message)
                return protocol.build_task(
                    ident,
                    context,
                    protocol.STATE_REJECTED,
                    message,
                    created_at=rec["created_iso"],
                ), None
            return super()._prepare_task(params, peer, agent)

    @property
    def name(self):
        return "link"

    async def connect(self, **kwargs):
        from gateway.status import acquire_scoped_lock

        if not configuration().get("enabled"):
            return False
        compatible()
        acquired, _ = acquire_scoped_lock("tailcat-link", str(home()))
        if not acquired:
            raise LinkError("Another link lifecycle owner is running for this profile")
        if not await super().connect(**kwargs):
            return False
        try:
            self.service = await asyncio.to_thread(Service, self)
        except Exception:
            await self.disconnect()
            raise
        return True

    async def disconnect(self):
        if self.service:
            service, self.service = self.service, None
            await asyncio.to_thread(service.close)
        await super().disconnect()
        from gateway.status import release_scoped_lock

        release_scoped_lock("tailcat-link", str(home()))
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
