"""Regression test: queued-request disconnect cancellation (2026-10-27).

A client whose request is admission-queued (model at its concurrency cap)
and who disconnects while queued must NOT later be admitted into the
engine. The queue loop polls the client socket; on FIN/RST it drops the
request with trace error_type=client_disconnected_queued (status 499) and
never calls the upstream, holding no slot.

Fixture: real ThreadingHTTPServer on 127.0.0.1:0, a fake model record
pinned at its cap by pre-inserted active leases, fairness classes that
enable a bounded queue, and a raw socket client that sends a complete
request then RSTs mid-queue.
"""
from __future__ import annotations

import json
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from lmo.config import load_config
from lmo.server import create_server
from lmo.state import StateStore

MODEL_ID = "fake/queued-model"
CAP = 4


class QueuedDisconnectCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "state.sqlite")
        cfg_path = Path(self.tmp.name) / "config.json"
        cfg_path.write_text(json.dumps({
            "state_path": self.db_path,
            "ram_gate": {"min_free_gb": 0},
            "endpoints": [],
            "policies": {"default": {"expose_to_openclaw": True,
                                     "max_concurrent_requests": CAP}},
            "fairness": {
                "models": {
                    MODEL_ID: {
                        "classes": {
                            "interactive": {"queue_timeout_seconds": 5,
                                            "queue_poll_seconds": 0.25},
                            "cron": {"queue_timeout_seconds": 5,
                                     "queue_poll_seconds": 0.25},
                        }
                    }
                }
            },
        }))
        cfg = load_config(cfg_path)
        self.store = StateStore(cfg.state_path)
        self.srv = create_server("127.0.0.1", 0, cfg, self.store)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

        now = time.time()
        self.store.upsert_live_model({
            "id": MODEL_ID,
            "provider": "fake",
            "endpoint": "fake",
            "route_model": "fake-model",
            "healthy": True,
            "loaded": True,
            "state": "ready",
            "routeable": True,
            "context_window": 8192,
            "max_output_tokens": 512,
            "last_checked_at": now,
            "checked_at": now,
        })
        # Pin the model at its cap so every incoming request must queue.
        for i in range(CAP):
            res = self.store.try_begin_request(MODEL_ID, CAP, request={
                "trace_id": f"pin-{i}", "caller": "pin",
                "traffic_class": "interactive",
            }, fairness={"enabled": False})
            assert res.get("ok"), res

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.store.close()
        self.tmp.cleanup()

    def _active_count(self) -> int:
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(
                "select count(*) from active_model_requests where model_id=?",
                (MODEL_ID,),
            ).fetchone()[0]
        finally:
            conn.close()

    def _trace_error_types(self) -> list[str]:
        conn = sqlite3.connect(self.db_path)
        try:
            return [r[0] for r in conn.execute("select error_type from traces")]
        finally:
            conn.close()

    def test_disconnect_while_queued_never_enters_engine(self):
        body = json.dumps({
            "model": MODEL_ID,
            "messages": [{"role": "user", "content": "queued then abandoned"}],
        }).encode()

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.connect(("127.0.0.1", self.srv.server_port))
        sock.sendall(
            b"POST /v1/chat/completions HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\n".encode()
            + b"Connection: close\r\n\r\n"
            + body
        )
        # Let the server consume the body and enter the queue loop.
        time.sleep(0.6)
        # Hard RST: SO_LINGER 0 forces RST on close.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                        b"\x01\x00\x00\x00\x00\x00\x00\x00")
        sock.close()

        deadline = time.time() + 8
        saw_cancel = False
        while time.time() < deadline:
            if "client_disconnected_queued" in self._trace_error_types():
                saw_cancel = True
                break
            time.sleep(0.1)

        self.assertTrue(saw_cancel,
                        f"expected client_disconnected_queued trace; got {self._trace_error_types()}")
        # No admission happened: the abandoned request never took a slot.
        self.assertEqual(self._active_count(), CAP)

    def test_connected_client_still_queues_then_429s(self):
        """Control: a live client keeps queueing (not falsely cancelled),
        and after the queue deadline exits as 429 model_busy."""
        body = json.dumps({
            "model": MODEL_ID,
            "messages": [{"role": "user", "content": "control"}],
        }).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.srv.server_port}/v1/chat/completions",
            data=body, headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=30)
            status = 200
        except urllib.error.HTTPError as e:
            status = e.code
        self.assertEqual(status, 429)
        self.assertNotIn("client_disconnected_queued", self._trace_error_types())
        self.assertEqual(self._active_count(), CAP)


if __name__ == "__main__":
    unittest.main()
