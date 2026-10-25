import time
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from lmo.codex_accounts import AccountPool, AccountProfile, AccountState, QuotaSnapshot
from lmo.codex_runtime import PooledCodexAdapter

MODEL = "gpt-6-astra"

class AccountRecoveryTests(unittest.TestCase):
    def make_pool(self):
        p = AccountProfile("herald", "group", entitled_models=frozenset({MODEL}),
                           quota=QuotaSnapshot(0.7), last_refresh=100.0)
        return AccountPool("pool", "group", [p], state_ttl_seconds=300), p

    def test_transient_refresh_failure_recovers_without_restart(self):
        pool, profile = self.make_pool()
        refresh = Mock(side_effect=[RuntimeError("temporary transport failure"),
            {"state": "healthy", "entitled_models": [MODEL], "quota": QuotaSnapshot(0.7)}])
        with patch("lmo.codex_accounts.time.monotonic", return_value=401.0):
            self.assertIsNone(pool.select(MODEL, "first", refresh=refresh))
        self.assertEqual(profile.state, AccountState.UNAVAILABLE)
        with patch("lmo.codex_accounts.time.monotonic", return_value=402.0):
            self.assertIsNone(pool.select(MODEL, "backoff", refresh=refresh))
        self.assertEqual(refresh.call_count, 1)
        with patch("lmo.codex_accounts.time.monotonic", return_value=407.0):
            selected = pool.select(MODEL, "recovered", refresh=refresh)
            self.assertIsNotNone(selected)
            with pool.lease(selected):
                self.assertEqual(profile.active_turns, 1)
        self.assertEqual(profile.active_turns, 0)
        self.assertEqual(profile.state, AccountState.HEALTHY)
        self.assertEqual(refresh.call_count, 2)

    def test_expired_active_profile_is_not_refreshed(self):
        pool, profile = self.make_pool()
        profile.active_turns = 1
        refresh = Mock()
        with patch("lmo.codex_accounts.time.monotonic", return_value=401.0):
            self.assertIsNone(pool.select(MODEL, "busy", refresh=refresh))
        refresh.assert_not_called()
        self.assertEqual(profile.state, AccountState.HEALTHY)

    def test_stale_active_profile_is_not_refreshed_by_runtime_preflight(self):
        pool, profile = self.make_pool()
        profile.active_turns = 1
        profile.stale = True
        provider = Mock()
        adapter = PooledCodexAdapter(SimpleNamespace(upstream_model=MODEL), pool,
                                     {"herald": SimpleNamespace(adapter=provider)})
        with self.assertRaises(RuntimeError):
            adapter.chat_completions({"messages": []})
        provider.read_account_state.assert_not_called()

    def test_auth_failure_is_not_automatically_reenabled(self):
        pool, profile = self.make_pool()
        profile.state = AccountState.AUTH_ERROR
        refresh = Mock()
        with patch("lmo.codex_accounts.time.monotonic", return_value=10000.0):
            self.assertIsNone(pool.select(MODEL, "auth", refresh=refresh))
        refresh.assert_not_called()

    def test_refresh_reservation_blocks_precomputed_lease(self):
        pool, profile = self.make_pool()
        with patch("lmo.codex_accounts.time.monotonic", return_value=100.0):
            selected = pool.select(MODEL, "selected")
            def refresh(_profile):
                with self.assertRaises(RuntimeError):
                    pool.lease(selected)
                return {"state": "healthy", "quota": QuotaSnapshot(0.7)}
            self.assertTrue(pool.refresh("herald", refresh))
            with pool.lease(pool.select(MODEL, "after")):
                self.assertEqual(profile.active_turns, 1)

    def test_stale_candidate_is_rechecked_before_refresh(self):
        pool, profile = self.make_pool()
        original = pool.refresh
        callback = Mock()
        leases = []
        def interleaved(profile_id, refresh, **kwargs):
            pool.update_quota(profile_id, QuotaSnapshot(0.7))
            leases.append(pool.lease(pool.select(MODEL, "other-request")))
            return original(profile_id, refresh, **kwargs)
        with patch("lmo.codex_accounts.time.monotonic", return_value=401.0):
            with patch.object(pool, "refresh", side_effect=interleaved):
                self.assertIsNone(pool.select(MODEL, "expired", refresh=callback))
        callback.assert_not_called()
        self.assertEqual(profile.state, AccountState.HEALTHY)
        for lease in leases:
            lease.release()

    def test_repeated_initialization_failures_recover_after_backoff(self):
        from lmo.codex_provider import CodexProviderAdapter
        from tests.test_codex_provider import FakeTransport
        class RecoveringTransport(FakeTransport):
            failures = 3
            def request(self, method, params):
                if method == "initialize" and self.failures:
                    self.failures -= 1
                    raise ConnectionError("temporary startup failure")
                if method == "account/read":
                    return {"account": {"type": "chatgpt"}}
                return super().request(method, params)
        pool, profile = self.make_pool()
        provider = CodexProviderAdapter(RecoveringTransport())
        pooled = PooledCodexAdapter(SimpleNamespace(upstream_model=MODEL), pool,
                                   {"herald": SimpleNamespace(adapter=provider)})
        with patch.object(provider, "discover_entitlements", return_value=(MODEL,)), patch.object(
                provider, "read_limits", return_value=SimpleNamespace(remaining_fraction=0.7, reset_at=None)):
            for now in (401.0, 407.0, 413.0):
                with patch("lmo.codex_accounts.time.monotonic", return_value=now):
                    self.assertIsNone(pool.select(MODEL, "failure", refresh=pooled._refresh))
            with patch("lmo.codex_accounts.time.monotonic", return_value=419.0):
                self.assertIsNotNone(pool.select(MODEL, "recovered", refresh=pooled._refresh))

    def test_excluded_account_does_not_hide_uninitialized_fallback(self):
        pool, profile = self.make_pool()
        pool.register(AccountProfile("other", "group"))
        refresh = Mock(return_value={"state": "healthy", "entitled_models": [MODEL],
                                     "quota": QuotaSnapshot(0.5)})
        with patch("lmo.codex_accounts.time.monotonic", return_value=100.0):
            selected = pool.select(MODEL, "fallback", exclude_profile_id="herald", refresh=refresh)
        self.assertIsNotNone(selected)
        self.assertEqual(selected.profile_id, "other")
        self.assertEqual(refresh.call_count, 1)

    def test_shared_adapter_recovery_cannot_close_another_pools_turn(self):
        from lmo.codex_provider import CodexProviderAdapter
        from tests.test_codex_provider import FakeTransport
        class Transport(FakeTransport):
            closed = 0
            def close(self):
                self.closed += 1
        transport = Transport(events=[
            {"type": "item.agent_message.delta", "delta": "ok"},
            {"type": "turn.completed"}])
        provider = CodexProviderAdapter(transport, containment_verified=True)
        stream = provider.chat_completions({"model": MODEL, "messages": []}, stream=True)
        pool, profile = self.make_pool()
        profile.state = AccountState.UNAVAILABLE
        pooled = PooledCodexAdapter(SimpleNamespace(upstream_model=MODEL), pool,
                                   {"herald": SimpleNamespace(adapter=provider)})
        try:
            with self.assertRaises(RuntimeError):
                pooled._refresh(profile)
            self.assertEqual(transport.closed, 0)
            chunks = list(stream)
            self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "stop")
        finally:
            stream.close()
