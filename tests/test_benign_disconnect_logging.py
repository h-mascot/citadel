"""Regression test for the ConnectionResetError log-flood.

Python's stdlib http.server dumps a full traceback to stderr whenever a
client resets/closes its socket before Citadel finishes reading a request
line. This happens routinely (tailnet keep-alive churn, health probes,
mobile clients backgrounding) and was flooding
~/.citadel/logs/launchd.err.log with hundreds of benign tracebacks.

LMOHTTPServer.handle_error() overrides the stdlib default to swallow
ConnectionResetError/BrokenPipeError/TimeoutError silently (or as one terse
line in verbose mode) while still surfacing genuine bugs via the default
handler.
"""
from __future__ import annotations

import io
import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

from lmo.config import load_config
from lmo.server import create_server
from lmo.state import StateStore


class BenignDisconnectLoggingCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg_path = Path(self.tmp.name) / "config.json"
        cfg_path.write_text(json.dumps({
            "state_path": str(Path(self.tmp.name) / "state.sqlite"),
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [],
            "policies": {"default": {"expose_to_openclaw": True}},
        }))
        cfg = load_config(cfg_path)
        self.store = StateStore(cfg.state_path)
        self.srv = create_server("127.0.0.1", 0, cfg, self.store)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.store.close()
        self.tmp.cleanup()

    def _reset_connection_without_sending_a_request(self):
        """Open a TCP connection, then RST it before any HTTP bytes go out.

        SO_LINGER with a 0 timeout forces close() to send a RST instead of
        a clean FIN — this is what reproduces ConnectionResetError on the
        server's rfile.readline() (the exact traceback seen in production
        logs from tailnet keep-alive churn and health probes).
        """
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.connect(("127.0.0.1", self.srv.server_port))
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
        sock.close()

    def test_reset_before_request_line_does_not_print_traceback(self):
        captured = io.StringIO()
        import sys
        original_stderr = sys.stderr
        sys.stderr = captured
        try:
            for _ in range(5):
                self._reset_connection_without_sending_a_request()
            # Give the daemon threads a moment to process each connection.
            deadline = time.time() + 2
            while time.time() < deadline:
                time.sleep(0.05)
        finally:
            sys.stderr = original_stderr

        output = captured.getvalue()
        self.assertNotIn("Traceback", output, msg=f"expected no traceback noise, got:\n{output}")
        self.assertNotIn("ConnectionResetError", output)

        # The server must still be alive and serving normal requests after
        # absorbing the resets — a broken handle_error override could crash
        # the request-processing thread instead of just suppressing output.
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{self.srv.server_port}/v1/models") as r:
            self.assertEqual(r.status, 200)

    def test_genuine_handler_exception_still_reaches_default_handler(self):
        """A real bug (non-connection exception) must still be logged."""
        captured = io.StringIO()
        import sys
        original_stderr = sys.stderr
        sys.stderr = captured
        try:
            self.srv.handle_error(request=None, client_address=("127.0.0.1", 0))
        except Exception:
            pass
        finally:
            sys.stderr = original_stderr
        # No exception was in flight (sys.exc_info() is (None, None, None)),
        # so the base handler runs and prints its generic banner.
        self.assertIn("Exception occurred", captured.getvalue())


if __name__ == "__main__":
    unittest.main()
