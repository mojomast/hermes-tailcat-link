"""Focused local security-contract tests (network evidence is in installed_flow)."""

from contextlib import ExitStack
import importlib.util
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "link_under_test", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
)
plugin = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = plugin
spec.loader.exec_module(plugin)
from link_under_test import support, runtime, cli


class Contracts(unittest.TestCase):
    def test_disabled_registration_has_no_process_or_network(self):
        class Context:
            def register_cli_command(self, *args, **kwargs):
                pass

            def register_platform(self, *args, **kwargs):
                pass

        with (
            patch(
                "subprocess.Popen", side_effect=AssertionError("process while disabled")
            ),
            patch("socket.socket", side_effect=AssertionError("socket while disabled")),
        ):
            from hermes_sdk.testing import FakeServices, TestHost

            self.assertFalse(hasattr(plugin, "register"))
            with TestHost(plugin.plugin, services=FakeServices()):
                pass

    def test_security_gate_setup_adapter_and_restart_fail_closed(self):
        from plugins.platforms.a2a import adapter
        from gateway.config import PlatformConfig

        support.compatible()
        source = Path(adapter.__file__).parent
        for name in support.HASHES:
            for missing in (False, True):
                with (
                    self.subTest(file=name, missing=missing),
                    tempfile.TemporaryDirectory() as d,
                ):
                    for filename in support.HASHES:
                        shutil.copy(source / filename, Path(d) / filename)
                    target = Path(d) / name
                    if missing:
                        target.unlink()
                    else:
                        target.write_bytes(
                            target.read_bytes() + b"\n# unreviewed change\n"
                        )
                    with ExitStack() as stack:
                        for filename, module in (
                            ("adapter.py", adapter),
                            ("protocol.py", adapter.protocol),
                            ("security.py", adapter.security),
                        ):
                            stack.enter_context(
                                patch.object(
                                    module, "__file__", str(Path(d) / filename)
                                )
                            )
                        # Use actual setup/factory/restart methods; each must stop
                        # before launching networking or provisioning any secret.
                        with (
                            patch(
                                "subprocess.Popen",
                                side_effect=AssertionError("helper started"),
                            ),
                            patch(
                                "socket.socket",
                                side_effect=AssertionError("listener started"),
                            ),
                        ):
                            for action in (
                                support.compatible,
                                lambda: cli.configure(None),
                                lambda: runtime.LinkAdapter(
                                    PlatformConfig(enabled=True)
                                ),
                                lambda: runtime.Service.start_helper(object()),
                            ):
                                with self.assertRaises((support.LinkError, OSError)):
                                    action()
        support.compatible()

    def test_request_gate_refuses_external_origins_without_connecting(self):
        with patch("socket.socket", side_effect=AssertionError("external connection")):
            for url in (
                "https://127.0.0.1/",
                "http://example.com/",
                "http://user@127.0.0.1/",
            ):
                with self.assertRaises(support.LinkError):
                    runtime.http_request(url)

    def test_headers_and_body_not_in_exception_text(self):
        import secrets

        secret = secrets.token_urlsafe(24)
        with self.assertRaises(support.LinkError) as err:
            runtime.http_request(
                "http://" + secret + "@127.0.0.1/", data=secret.encode()
            )
        self.assertNotIn(secret, str(err.exception))

    def test_actual_task_store_limits_survive_detached_callers(self):
        import threading
        from plugins.platforms.a2a import protocol

        for count, peer_names in (
            (2, ["alice"] * 2),
            (8, [f"peer-{i}" for i in range(8)]),
        ):
            adapter = runtime.LinkAdapter.__new__(runtime.LinkAdapter)
            adapter.tasks = protocol.TaskStore()
            adapter._task_admission_lock = threading.Lock()
            adapter._agents = {"": {"slug": "", "tenant": ""}}
            for i, peer in enumerate(peer_names):
                adapter.tasks.create(str(i), "context", peer)
            rejected, pending = adapter._prepare_task(
                {
                    "message": protocol.text_message(
                        protocol.ROLE_USER, "must not execute"
                    )
                },
                "alice",
            )
            self.assertIsNone(pending)
            self.assertEqual(rejected["status"]["state"], protocol.STATE_REJECTED)
            self.assertEqual(
                adapter.tasks.get(rejected["id"], peer="alice")["state"],
                protocol.STATE_REJECTED,
            )

    def test_wrong_git_revision_refused(self):
        with mock.patch.object(
            support.subprocess,
            "run",
            return_value=SimpleNamespace(stdout="unsupported-revision"),
        ):
            with self.assertRaises(support.LinkError):
                support.compatible()

    def test_disabled_cutoff_precedes_admission_and_ack(self):
        import threading

        service = runtime.Service.__new__(runtime.Service)
        service.stopped = threading.Event()
        service.stopped.set()
        with self.assertRaises(support.LinkError):
            service.admitted("unused")
        with self.assertRaises(support.LinkError):
            service.outbound_admitted("unused")
        with self.assertRaises(support.LinkError):
            service.route("/", "POST", {}, b"{}")
        with self.assertRaises(support.LinkError):
            service.enroll("unused", "unused", {}, True)


if __name__ == "__main__":
    unittest.main()
