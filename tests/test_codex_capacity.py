import threading
import time
import unittest
from unittest.mock import Mock, patch

from lmo.codex_accounts import AccountPool, AccountProfile, AccountState, QuotaSnapshot
from lmo.codex_runtime import PooledCodexAdapter
from lmo.server import _classify_upstream_exception
from tests import test_codex_pool_adapter as fixtures


class CodexCapacityTests(unittest.TestCase):
    def make_pool(self):
        profile = AccountProfile("a", "group", state=AccountState.HEALTHY,
                                 entitled_models=frozenset({"gpt-5.6-luna"}),
                                 quota=QuotaSnapshot(1.0), last_refresh=time.monotonic())
        pool = AccountPool("pool", "group", [profile])
        adapter = fixtures.Adapter("a")
        route = fixtures.CodexPoolAdapterTests()._route()
        pooled = PooledCodexAdapter(route, pool, {"a": fixtures.resources("a", adapter)})
        return pool, adapter, pooled

    def test_waits_for_busy_account_then_runs_once(self):
        pool, adapter, pooled = self.make_pool()
        lease = pool.lease(pool.select("gpt-5.6-luna", "held"))
        timer = threading.Timer(0.03, lease.release)
        timer.start()
        try:
            result = pooled.chat_completions({"messages": []})
            self.assertEqual(result["model"], "gpt-5.6-luna")
            self.assertEqual(adapter.calls, 1)
            self.assertEqual(pool.get("a").active_turns, 0)
        finally:
            timer.join()
            lease.release()

    def test_busy_timeout_is_typed_retryable_429_not_502(self):
        pool, adapter, pooled = self.make_pool()
        lease = pool.lease(pool.select("gpt-5.6-luna", "held"))
        pooled.CAPACITY_WAIT_SECONDS = 0
        try:
            with self.assertRaises(RuntimeError) as caught:
                pooled.chat_completions({"messages": []})
            classification = _classify_upstream_exception(caught.exception)
            self.assertEqual(classification["status"], 429)
            self.assertEqual(classification["error_type"], "accounts_busy")
            self.assertTrue(classification["retryable"])
            self.assertEqual(adapter.calls, 0)
        finally:
            lease.release()

    def test_quota_exhaustion_is_not_reclassified_as_capacity(self):
        pool, adapter, pooled = self.make_pool()
        pool.get("a").quota = QuotaSnapshot(0.0)
        with self.assertRaises(RuntimeError) as caught:
            pooled.chat_completions({"messages": []})
        classification = _classify_upstream_exception(caught.exception)
        self.assertEqual(classification["status"], 429)
        self.assertEqual(classification["error_type"], "all_accounts_rate_limited")
        self.assertEqual(adapter.calls, 0)

    def test_busy_but_stale_profile_is_not_eligible_capacity(self):
        pool, _, _ = self.make_pool()
        pool.get("a").active_turns = 1
        pool.get("a").stale = True
        self.assertEqual(pool.exhaustion_status("gpt-5.6-luna").reason, "no_eligible_account")

    def test_capacity_poll_does_not_refresh_active_transport(self):
        pool, adapter, pooled = self.make_pool()
        lease = pool.lease(pool.select("gpt-5.6-luna", "held"))
        original = pool.select
        calls = []

        def select(*args, **kwargs):
            calls.append(kwargs.get("refresh"))
            if len(calls) == 2:
                lease.release()
            return original(*args, **kwargs)

        try:
            with patch.object(pool, "select", side_effect=select):
                pooled.chat_completions({"messages": []})
            self.assertEqual(len(calls), 2)
            self.assertIsNone(calls[1])
            self.assertEqual(adapter.calls, 1)
        finally:
            lease.release()

    def test_deadline_expiring_during_sleep_does_not_start_turn(self):
        pool, adapter, pooled = self.make_pool()
        lease = pool.lease(pool.select("gpt-5.6-luna", "held"))
        clock = [time.monotonic()]
        pooled.CAPACITY_WAIT_SECONDS = 0.05

        def delayed_sleep(_seconds):
            clock[0] += 1
            lease.release()

        try:
            with patch("lmo.codex_runtime.time.monotonic", side_effect=lambda: clock[0]), patch("lmo.codex_runtime.time.sleep", side_effect=delayed_sleep):
                with self.assertRaises(RuntimeError) as caught:
                    pooled.chat_completions({"messages": []})
            self.assertEqual(_classify_upstream_exception(caught.exception)["status"], 429)
            self.assertEqual(adapter.calls, 0)
        finally:
            lease.release()

    def test_stream_retry_preserves_original_capacity_deadline(self):
        _, _, pooled = self.make_pool()
        clock = [time.monotonic()]
        deadlines = []

        def open_stream(*_args, **kwargs):
            deadlines.append(kwargs["capacity_deadline"])
            clock[0] += 29
            stream = fixtures.FailsBeforeOutput() if len(deadlines) == 1 else iter([{"ok": True}])
            return stream, Mock(), "a"

        with patch("lmo.codex_runtime.time.monotonic", side_effect=lambda: clock[0]), patch.object(pooled, "_open_stream", side_effect=open_stream):
            self.assertEqual(list(pooled.chat_completions({"messages": []}, stream=True)), [{"ok": True}])
        self.assertEqual(len(deadlines), 2)
        self.assertEqual(deadlines[0], deadlines[1])
