"""Actual socket saturation of the production bounded facade server."""

import http.client
from http.server import BaseHTTPRequestHandler
import threading
from concurrent.futures import ThreadPoolExecutor
import unittest
from test_contracts import runtime


class Saturation(unittest.TestCase):
    def test_facade_overflow_and_recovery(self):
        release = threading.Event()
        entered = threading.Condition()
        count = [0]

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                with entered:
                    count[0] += 1
                    entered.notify_all()
                if not release.wait(5):
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

        server = runtime.BoundedServer(("127.0.0.1", 0), Handler)
        # Same production mechanism with a small fixture quota; no exposed
        # runtime setting or authorization/transport replacement.
        server.slots = threading.BoundedSemaphore(2)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()

        def request():
            conn = http.client.HTTPConnection(
                "127.0.0.1", server.server_port, timeout=3
            )
            try:
                conn.request("GET", "/")
                r = conn.getresponse()
                r.read()
                return r.status
            finally:
                conn.close()

        try:
            with ThreadPoolExecutor() as pool:
                first = pool.submit(request)
                second = pool.submit(request)
                try:
                    with entered:
                        self.assertTrue(
                            entered.wait_for(lambda: count[0] == 2, timeout=3)
                        )
                    with self.assertRaises((OSError, http.client.HTTPException)):
                        request()
                    self.assertEqual(count[0], 2)
                finally:
                    release.set()
                self.assertEqual(first.result(timeout=3), 200)
                self.assertEqual(second.result(timeout=3), 200)
            self.assertEqual(request(), 200)
        finally:
            release.set()
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
