import threading
import time
import unittest
from unittest.mock import Mock, patch

from lmo.codex_accounts import AccountFailure, AccountPool, AccountProfile, AccountState, QuotaSnapshot
from lmo.codex_runtime import CodexAccountUnavailable, PooledCodexAdapter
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

    def test_last_account_refreshing_waits_and_admits_on_completion(self):
        pool, adapter, pooled = self.make_pool()
        pooled.CAPACITY_POLL_SECONDS = 1.0
        started = threading.Event()
        finish = threading.Event()

        def refresh(_profile):
            started.set()
            finish.wait(2)
            return {"state": AccountState.HEALTHY}

        worker = threading.Thread(target=pool.refresh, args=("a", refresh))
        worker.start()
        self.assertTrue(started.wait(1))
        self.assertIn("refreshing", pool.exhaustion_status("gpt-5.6-luna").detail["accounts"][0]["reasons"])
        timer = threading.Timer(0.03, finish.set)
        timer.start()
        try:
            before = time.monotonic()
            result = pooled.chat_completions({"messages": []})
            self.assertLess(time.monotonic() - before, 0.3)
            self.assertEqual(result["model"], "gpt-5.6-luna")
            self.assertEqual(adapter.calls, 1)
            self.assertEqual(pool.get("a").active_turns, 0)
        finally:
            finish.set()
            timer.join()
            worker.join(2)

    def test_release_notification_wakes_admission_before_fallback_poll(self):
        pool, adapter, pooled = self.make_pool()
        lease = pool.lease(pool.select("gpt-5.6-luna", "held"))
        pooled.CAPACITY_POLL_SECONDS = 1.0
        # Stretch the old sleep-based baseline to the same one-second poll.
        sleep = time.sleep
        timer = threading.Timer(0.03, lease.release)
        timer.start()
        try:
            with patch("lmo.codex_runtime.time.sleep", side_effect=lambda _: sleep(1)):
                started = time.monotonic()
                pooled.chat_completions({"messages": []})
                elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.3)
            self.assertEqual(adapter.calls, 1)
        finally:
            timer.join()
            lease.release()

    def test_failure_detail_records_account_eligibility_reasons(self):
        pool, _, pooled = self.make_pool()
        pool.get("a").active_turns = 1
        for name, state, quota in (
            ("unavailable", AccountState.HEALTHY, 1.0),
            ("rate", AccountState.RATE_LIMITED, 1.0),
            ("quota", AccountState.HEALTHY, 0.0),
            ("auth", AccountState.AUTH_ERROR, 1.0),
        ):
            pool.register(AccountProfile(name, "group", state=state,
                          entitled_models={"gpt-5.6-luna"}, quota=QuotaSnapshot(quota),
                          last_refresh=time.monotonic()))
        before = time.time()
        pool.record_failure("unavailable", AccountFailure.UNAVAILABLE)
        pooled.CAPACITY_WAIT_SECONDS = 0
        with self.assertRaises(CodexAccountUnavailable) as caught:
            pooled.chat_completions({"messages": []})
        detail = caught.exception.status.detail
        accounts = {entry["account_hash"]: entry for entry in detail["accounts"]}
        for name, reason in (("a", "busy"), ("unavailable", "unavailable"),
                             ("rate", "rate_limited"), ("quota", "quota"), ("auth", "auth")):
            self.assertIn(reason, accounts[pool.get(name).account_hash]["reasons"])
        self.assertGreaterEqual(accounts[pool.get("unavailable").account_hash]["unavailable_since"], before)
        self.assertEqual(caught.exception.diagnostics["codex_pool_eligibility"], detail)
        self.assertFalse(detail["truncated"])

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

    def test_deadline_expiring_during_wait_does_not_start_turn(self):
        pool, adapter, pooled = self.make_pool()
        lease = pool.lease(pool.select("gpt-5.6-luna", "held"))
        clock = [time.monotonic()]
        pooled.CAPACITY_WAIT_SECONDS = 0.05

        def delayed_wait(_version, _seconds):
            clock[0] += 1
            lease.release()

        try:
            with patch("lmo.codex_runtime.time.monotonic", side_effect=lambda: clock[0]), patch.object(pool, "wait_for_change", side_effect=delayed_wait):
                with self.assertRaises(RuntimeError) as caught:
                    pooled.chat_completions({"messages": []})
            self.assertEqual(caught.exception.status.detail["accounts"][0]["reasons"], [])
            self.assertEqual(adapter.calls, 0)
        finally:
            lease.release()

    def test_refresh_cannot_extend_admission_deadline(self):
        pool, adapter, pooled = self.make_pool()
        started = threading.Event()
        finish = threading.Event()
        pooled.CAPACITY_WAIT_SECONDS = 0.05

        def refresh(_profile):
            started.set()
            finish.wait(2)
            return {"state": AccountState.HEALTHY}

        worker = threading.Thread(target=pool.refresh, args=("a", refresh))
        worker.start()
        try:
            self.assertTrue(started.wait(1))
            before = time.monotonic()
            with self.assertRaises(CodexAccountUnavailable) as caught:
                pooled.chat_completions({"messages": []})
            elapsed = time.monotonic() - before
            self.assertGreaterEqual(elapsed, 0.04)
            self.assertLess(elapsed, 0.3)
            self.assertEqual(caught.exception.status.reason, "no_eligible_account")
            self.assertEqual(adapter.calls, 0)
        finally:
            finish.set()
            worker.join(2)

    def test_failed_refresh_notifies_and_does_not_serve_stale_entitlement(self):
        pool, adapter, pooled = self.make_pool()
        started = threading.Event()
        finish = threading.Event()
        pooled.CAPACITY_POLL_SECONDS = 1.0

        def refresh(_profile):
            started.set()
            finish.wait(2)
            raise RuntimeError("transport initialization failed")

        worker = threading.Thread(target=pool.refresh, args=("a", refresh))
        worker.start()
        self.assertTrue(started.wait(1))
        # Complete only once the admission loop has reached its wait boundary.
        wait = pool.wait_for_change

        def complete_then_wait(version, timeout):
            finish.set()
            wait(version, timeout)

        try:
            before = time.monotonic()
            with patch.object(pool, "wait_for_change", side_effect=complete_then_wait):
                with self.assertRaises(CodexAccountUnavailable) as caught:
                    pooled.chat_completions({"messages": []})
            self.assertLess(time.monotonic() - before, 0.3)
            self.assertEqual(caught.exception.status.detail["accounts"][0]["reasons"], ["unavailable"])
            self.assertEqual(pool.get("a").entitled_models, frozenset({"gpt-5.6-luna"}))
            self.assertEqual(adapter.calls, 0)
        finally:
            finish.set()
            worker.join(2)

    def test_release_between_selection_and_wait_is_not_lost(self):
        pool, adapter, pooled = self.make_pool()
        lease = pool.lease(pool.select("gpt-5.6-luna", "held"))
        pooled.CAPACITY_POLL_SECONDS = 1.0
        original = pool.exhaustion_status

        def release_after_status(*args, **kwargs):
            status = original(*args, **kwargs)
            lease.release()
            return status

        try:
            before = time.monotonic()
            with patch.object(pool, "exhaustion_status", side_effect=release_after_status):
                pooled.chat_completions({"messages": []})
            self.assertLess(time.monotonic() - before, 0.3)
            self.assertEqual(adapter.calls, 1)
        finally:
            lease.release()

    def test_release_between_selection_and_exhaustion_reselects(self):
        pool, adapter, pooled = self.make_pool()
        lease = pool.lease(pool.select("gpt-5.6-luna", "held"))
        original = pool.select

        def release_after_selection(*args, **kwargs):
            selection = original(*args, **kwargs)
            lease.release()
            return selection

        try:
            with patch.object(pool, "select", side_effect=release_after_selection):
                pooled.chat_completions({"messages": []})
            self.assertEqual(adapter.calls, 1)
        finally:
            lease.release()

    def test_unrelated_or_excluded_refresh_does_not_cause_recovery_wait(self):
        for blocker in ("excluded", "not_entitled", "auth", "disabled", "tools_enabled"):
            with self.subTest(blocker=blocker):
                pool, _, _ = self.make_pool()
                profile = pool.get("a")
                if blocker == "not_entitled":
                    profile.entitled_models = frozenset({"other-model"})
                elif blocker == "auth":
                    profile.state = AccountState.AUTH_ERROR
                elif blocker == "disabled":
                    profile.enabled = False
                elif blocker == "tools_enabled":
                    profile.tools_disabled = False

                def check_during_refresh(_profile):
                    status = pool.exhaustion_status("gpt-5.6-luna",
                        exclude_profile_id="a" if blocker == "excluded" else None)
                    self.assertFalse(status.refreshing)
                    return {"state": profile.state}

                # refresh() catches callback exceptions, so assert its result too.
                self.assertTrue(pool.refresh("a", check_during_refresh))

    def test_eligibility_detail_is_bounded_and_unavailable_time_clears_on_recovery(self):
        pool, _, _ = self.make_pool()
        pool.record_failure("a", AccountFailure.UNAVAILABLE)
        since = pool.exhaustion_status("gpt-5.6-luna").detail["accounts"][0]["unavailable_since"]
        pool.record_failure("a", AccountFailure.UNAVAILABLE)
        self.assertEqual(pool.exhaustion_status("gpt-5.6-luna").detail["accounts"][0]["unavailable_since"], since)
        self.assertTrue(pool.refresh("a", lambda _: {"state": AccountState.HEALTHY}))
        self.assertNotIn("unavailable_since", pool.exhaustion_status("gpt-5.6-luna").detail["accounts"][0])
        for i in range(70):
            pool.register(AccountProfile(f"extra-{i}", "group"))
        detail = pool.exhaustion_status("gpt-5.6-luna").detail
        self.assertEqual(len(detail["accounts"]), 64)
        self.assertTrue(detail["truncated"])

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
