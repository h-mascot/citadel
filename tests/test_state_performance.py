from __future__ import annotations

from pathlib import Path
import json
import sqlite3
import tempfile
import unittest
from unittest import mock

from lmo.catalog import ModelRecord
from lmo.state import StateStore


class StateStoreHotPathTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = StateStore(Path(self.tmp.name) / "state.sqlite")
        self.store.save_catalog([
            ModelRecord(
                id="provider/model",
                provider="provider",
                endpoint="http://127.0.0.1:1/v1",
                route_model="model",
                configured=True,
                routeable=True,
                healthy=True,
                loaded=True,
                state="ready",
                benchmark_eligible=False,
                expose_to_openclaw=True,
                failure_domain="synthetic",
            )
        ])

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_admission_skips_active_row_decode_when_fairness_is_disabled(self) -> None:
        with mock.patch.object(
            self.store,
            "_active_requests_for_model",
            side_effect=AssertionError("fairness-disabled admission decoded active rows"),
        ):
            result = self.store.try_begin_request(
                "provider/model",
                1,
                request={"trace_id": "hot-path", "caller": "test"},
                fairness={},
            )

        self.assertTrue(result["ok"])
        self.store.end_request("provider/model", ok=True, request_id="hot-path")

    def test_find_model_resolves_id_or_route_model_without_full_catalog_scan(self) -> None:
        by_id = self.store.find_model("provider/model")
        by_route = self.store.find_model("model")
        self.assertEqual(by_id["id"] if by_id else None, "provider/model")
        self.assertEqual(by_route["id"] if by_route else None, "provider/model")

    def test_find_model_preserves_lexical_collision_precedence(self) -> None:
        self.store.save_catalog([
            ModelRecord(
                id="provider/a",
                provider="provider",
                endpoint="http://127.0.0.1:1/v1",
                route_model="provider/z",
                configured=True,
                routeable=True,
                healthy=True,
                loaded=True,
                state="ready",
                benchmark_eligible=False,
                expose_to_openclaw=True,
                failure_domain="synthetic",
            ),
            ModelRecord(
                id="provider/z",
                provider="provider",
                endpoint="http://127.0.0.1:1/v1",
                route_model="provider/z-upstream",
                configured=True,
                routeable=True,
                healthy=True,
                loaded=True,
                state="ready",
                benchmark_eligible=False,
                expose_to_openclaw=True,
                failure_domain="synthetic",
            ),
        ])
        self.assertEqual(self.store.find_model("provider/z")["id"], "provider/a")

    def test_fairness_enabled_still_uses_active_rows_for_capacity_policy(self) -> None:
        fairness = {
            "enabled": True,
            "classes": {"interactive": {"max_concurrent": 1}},
        }
        first = self.store.try_begin_request(
            "provider/model",
            2,
            request={"trace_id": "first", "caller": "Book"},
            fairness=fairness,
        )
        self.assertTrue(first["ok"])

        second = self.store.try_begin_request(
            "provider/model",
            2,
            request={"trace_id": "second", "caller": "Scotty"},
            fairness=fairness,
        )
        self.assertFalse(second["ok"])
        self.assertEqual(second["reason"], "interactive_busy")
        self.store.end_request("provider/model", ok=True, request_id="first")

    def test_admission_event_rolls_back_and_completion_cleanup_survives_event_failure(self) -> None:
        with mock.patch.object(
            self.store,
            "_insert_event",
            side_effect=RuntimeError("synthetic event failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "synthetic event failure"):
                self.store.try_begin_request(
                    "provider/model",
                    1,
                    request={"trace_id": "rollback-start", "caller": "test"},
                )

        snapshot = self.store.get_model("provider/model")
        self.assertIsNotNone(snapshot)
        assert snapshot is not None
        self.assertEqual(snapshot["active_requests"], 0)
        self.assertEqual(
            self.store.conn.execute("select count(*) from active_model_requests").fetchone()[0],
            0,
        )

        observer = sqlite3.connect(self.store.path)
        try:
            for trigger_name, raise_kind in (("reject_completion_fail", "FAIL"), ("reject_completion_rollback", "ROLLBACK")):
                with self.subTest(raise_kind=raise_kind):
                    request_id = f"rollback-end-{raise_kind.lower()}"
                    admitted = self.store.try_begin_request(
                        "provider/model",
                        1,
                        request={"trace_id": request_id, "caller": "test"},
                    )
                    self.assertTrue(admitted["ok"])
                    self.store.conn.execute(
                        f"create trigger {trigger_name} before insert on events "
                        f"when new.kind='request_finished' begin select raise({raise_kind}, 'synthetic completion failure'); end"
                    )
                    self.store.conn.commit()
                    with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic completion failure"):
                        self.store.end_request("provider/model", ok=True, request_id=request_id)

                    observer_active = observer.execute(
                        "select count(*) from active_model_requests where request_id=?",
                        (request_id,),
                    ).fetchone()[0]
                    self.assertEqual(observer_active, 0)
                    observer_snapshot = observer.execute(
                        "select payload from model_snapshots where model_id=?",
                        ("provider/model",),
                    ).fetchone()
                    self.assertIsNotNone(observer_snapshot)
                    self.assertEqual(json.loads(observer_snapshot[0])["active_requests"], 0)
                    self.store.conn.execute(f"drop trigger {trigger_name}")
                    self.store.conn.commit()
        finally:
            observer.close()

        next_request = self.store.try_begin_request(
            "provider/model",
            1,
            request={"trace_id": "after-event-failure", "caller": "test"},
        )
        self.assertTrue(next_request["ok"])
        self.store.end_request("provider/model", ok=True, request_id="after-event-failure")


if __name__ == "__main__":
    unittest.main()
