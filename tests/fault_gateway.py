"""Test-only process launcher. Never imported by the plugin.

Trace committed source at selected durability boundaries without replacing
transport, authorization, storage, or return values. Only the disposable
profile's private fixture files can arm a bounded pause or abrupt process exit.
"""

import json
import linecache
import os
from pathlib import Path
import runpy
import sys
import threading
import time

home = Path(os.environ["HERMES_HOME"])
arm = home / "fixture-arm.json"
hit = home / "fixture-hit"
release = home / "fixture-release"
seeded = False


def trace(frame, event, arg):
    global seeded
    if not frame.f_code.co_filename.endswith("/tailcat-link/runtime.py"):
        return None
    obj = frame.f_locals.get("self")
    if (
        event == "return"
        and frame.f_code.co_name == "__init__"
        and type(obj).__name__ == "Service"
        and not seeded
    ):
        seeded = True
        if obj.cfg.get("receive"):
            for name in ("fixture-legacy-empty", "fixture-legacy-missing"):
                obj.adapter.tasks.create(name, "fixture-context", "")
                obj.adapter.tasks.complete(name, "fixture seed", state="completed")
            with obj.adapter.tasks._lock:
                obj.adapter.tasks._tasks["fixture-legacy-missing"].pop("peer", None)
    if not arm.exists():
        return trace
    try:
        spec = json.loads(arm.read_text())
    except (OSError, ValueError):
        return trace
    if frame.f_code.co_name != spec["function"] or event != spec.get("event", "line"):
        return trace
    if any(frame.f_locals.get(k) != v for k, v in spec.get("where", {}).items()):
        return trace
    if any(frame.f_locals.get(k) is None for k in spec.get("nonnull", [])):
        return trace
    if (
        spec.get("rpc_method")
        and (frame.f_locals.get("rpc") or {}).get("method") != spec["rpc_method"]
    ):
        return trace
    if event == "line" and spec["line"] not in linecache.getline(
        frame.f_code.co_filename, frame.f_lineno
    ):
        return trace
    try:
        arm.unlink()
    except FileNotFoundError:
        return trace
    hit.write_text("boundary reached\n")
    if spec.get("action", "kill") == "kill":
        os._exit(91)
    deadline = time.monotonic() + 25
    while not release.exists():
        if time.monotonic() > deadline:
            os._exit(92)
        time.sleep(0.02)
    return trace


sys.settrace(trace)
threading.settrace(trace)
sys.argv = ["hermes", "gateway", "run"]
runpy.run_module("hermes_cli.main", run_name="__main__")
