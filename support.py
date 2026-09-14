"""Profile state, pinned compatibility and private helper control."""

import hashlib
import json
import os
from pathlib import Path
import queue
import subprocess
import threading

PIN = "a7bf30bbdf30ea7c04deff1083eb5bc336c4f5e4"
HASHES = {
    "adapter.py": "118edf832ef2a134adf9b8f524ed9cb02f589456eedb6c3c0287d9671ccd1bae",
    "protocol.py": "eeccc92e1f62fbdaf20e982011269f50b4dc8e524ea90732e51e7ed9a7362cc7",
    "security.py": "eab54f9e7baaa4e09066efe85a22f0b5420d2b9fdfa0e9659be12743617864fc",
}


class LinkError(ValueError):
    pass


def compatible():
    from plugins.platforms.a2a import adapter

    modules = {
        "adapter.py": adapter,
        "protocol.py": adapter.protocol,
        "security.py": adapter.security,
    }
    try:
        root = Path(adapter.__file__).resolve().parent
        valid = all(
            Path(modules[n].__file__).resolve().parent == root
            and hashlib.sha256(Path(modules[n].__file__).read_bytes()).hexdigest() == h
            for n, h in HASHES.items()
        )
        if valid:
            revision = subprocess.run(
                ["git", "-C", str(root.parents[2]), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
                timeout=5,
            ).stdout.strip()
            valid = revision == PIN
    except (OSError, AttributeError, TypeError, subprocess.SubprocessError):
        valid = False
    if not valid:
        raise LinkError(
            "Receiving requires the reviewed A2A compatibility base "
            + PIN
            + "; no changes were made to Hermes"
        )


def home():
    from hermes_constants import get_hermes_home

    return get_hermes_home()


def secret_set(ref, value):
    from hermes_cli.config import save_env_value, get_env_value_prefer_dotenv

    save_env_value(ref, value)
    (home() / ".env").chmod(0o600)
    if get_env_value_prefer_dotenv(ref) != value:
        raise LinkError("Cannot provision profile secret; check managed configuration")


def secret_get(ref):
    from hermes_cli.config import get_env_value_prefer_dotenv

    return get_env_value_prefer_dotenv(ref) or ""


def secret_delete(ref):
    from hermes_cli.config import remove_env_value

    remove_env_value(ref)
    os.environ.pop(ref, None)


def configuration():
    from hermes_cli.config import load_config

    return load_config().get("tailcat_link", {})


def config_update(fn):
    from hermes_cli.config import load_config, save_config

    c = load_config()
    fn(c)
    save_config(c)


class Helper:
    def __init__(self, path, expected_hash=None):
        self.lock = threading.RLock()
        if (
            expected_hash
            and hashlib.sha256(Path(path).read_bytes()).hexdigest() != expected_hash
        ):
            raise LinkError("Helper changed since setup; rerun explicit setup")
        self.proc = subprocess.Popen(
            [str(path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        self.responses = queue.Queue(maxsize=2)

        def read():
            try:
                while True:
                    line = self.proc.stdout.readline(1_048_577)
                    if not line or len(line) > 1_048_576:
                        break
                    self.responses.put(json.loads(line), timeout=1)
            except Exception:
                pass
            try:
                self.responses.put(None, timeout=1)
            except queue.Full:
                pass

        self.reader = threading.Thread(target=read, daemon=True)
        self.reader.start()
        try:
            hello = self.call("hello")
            if hello != {"version": 1, "tailcat": "v0.6.0"}:
                raise LinkError("Incompatible helper; build the pinned v1 helper")
        except Exception:
            self.close()
            raise

    def call(self, op, **data):
        with self.lock:
            try:
                self.proc.stdin.write(
                    (json.dumps(dict(v=1, op=op, **data)) + "\n").encode()
                )
                self.proc.stdin.flush()
                response = self.responses.get(timeout=30)
                if not response or response.get("v") != 1 or not response.get("ok"):
                    reason = (response or {}).get("error", "Helper stopped")
                    raise LinkError(reason)
                return response["result"]
            except (OSError, queue.Empty, ValueError) as exc:
                if isinstance(exc, LinkError):
                    raise
                self.close()
                raise LinkError(
                    "Helper unavailable; outcome of an in-flight request may be unknown"
                ) from None

    def close(self):
        if self.proc.poll() is None:
            self.proc.stdin.close()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
        self.proc.stdout.close()
