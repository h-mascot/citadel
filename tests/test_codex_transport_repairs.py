"""Regressions for the EntityBuilder transport review, using isolated fakes/pipes."""
import unittest
from unittest.mock import patch

from lmo.codex_accounts import AccountPool, AccountProfile, AccountState, QuotaSnapshot
from lmo.codex_provider import AuthenticationProviderFailure, CodexProviderAdapter, ProviderState
from lmo.codex_runtime import PooledCodexAdapter
from test_codex_provider import FakeTransport
from test_codex_pool_adapter import Adapter, resources
from types import SimpleNamespace


class QuotaAndAuthenticationTests(unittest.TestCase):
    def test_quota_windows_denial_and_recovery_point(self):
        cases = [
            ({}, None, None),
            ({"primary": {"usedPercent": 10, "resetsAt": 100}}, .9, 100),
            ({"primary": {"usedPercent": 10, "resetsAt": 100}, "secondary": {"usedPercent": 100, "resetsAt": 900}}, 0, 900),
            ({"primary": {"usedPercent": 100, "resetsAt": 900}, "secondary": {"usedPercent": 10, "resetsAt": 100}}, 0, 900),
            ({"primary": {"usedPercent": 100, "resetsAt": 100}, "secondary": {"usedPercent": 100, "resetsAt": 900}}, 0, 900),
            ({"primary": {"usedPercent": 100}, "secondary": {"usedPercent": 100, "resetsAt": 900}}, 0, None),
            ({"ordinaryUsageAllowed": False}, 0, None),
            ({"primary": {"usedPercent": 10, "resetsAt": 100}, "secondary": {"usedPercent": 20, "resetsAt": 900}, "ordinaryUsageAllowed": False}, 0, 900),
            ({"primary": {"usedPercent": 10}, "secondary": None, "ordinaryUsageAllowed": True}, .9, None),
        ]
        for snapshot, remaining, reset in cases:
            with self.subTest(snapshot=snapshot):
                class Limits(FakeTransport):
                    def request(self, method, params):
                        if method == "account/rateLimits/read":
                            return {"rateLimits": snapshot}
                        return super().request(method, params)
                limits = CodexProviderAdapter(Limits()).read_limits()
                self.assertEqual(limits.remaining_fraction, remaining)
                self.assertEqual(limits.reset_at, reset)

    def test_blocked_account_skipped_until_reset_and_revalidated(self):
        model = "gpt-5.6-luna"
        class Limited(Adapter):
            def read_limits(self):
                return ProviderState(True, remaining_fraction=0, reset_at=900)
        pool = AccountPool("pool", "g", [AccountProfile("a", "g", priority=1), AccountProfile("b", "g", priority=2)])
        first, second = Limited("a"), Adapter("b")
        pooled = PooledCodexAdapter(SimpleNamespace(upstream_model=model), pool, {"a": resources("a", first), "b": resources("b", second)})
        with patch("lmo.codex_accounts.time.time", return_value=100):
            self.assertEqual(pooled.chat_completions({"messages": []})["name"], "b")
            self.assertFalse(pool._refresh_due(pool.get("a"), 1000))
        with patch("lmo.codex_accounts.time.time", return_value=900):
            self.assertTrue(pool._refresh_due(pool.get("a"), 1000))
            # Reset alone does not make the account eligible.
            self.assertEqual([p.profile_id for p in pool.eligible(model)], ["b"])
            self.assertTrue(pool.refresh("a", lambda _: {"state": "healthy", "quota": QuotaSnapshot(.9)}))
        self.assertEqual(pool.select(model, "trace").profile_id, "a")
        self.assertEqual(first.calls, 0)
        self.assertTrue(all(p.active_turns == 0 for p in pool.profiles))

    def test_structured_auth_rejections_are_typed(self):
        for error in ({"code": "unauthorized"}, {"data": {"code": "invalid_grant"}}, {"httpStatusCode": 401}, {"code": "token_revoked"}):
            class Rejected(FakeTransport):
                def request(self, method, params):
                    if method == "account/read":
                        return {"error": error}
                    return super().request(method, params)
            with self.subTest(error=error), self.assertRaises(AuthenticationProviderFailure):
                CodexProviderAdapter(Rejected()).read_account_state()

    def test_auth_failure_removes_account_without_replaying_request(self):
        for stream in (False, True):
            class Rejected(Adapter):
                def chat_completions(self, request, *, stream=False):
                    self.calls += 1
                    if stream:
                        def events():
                            raise AuthenticationProviderFailure()
                            yield
                        return events()
                    raise AuthenticationProviderFailure()
            pool = AccountPool("pool", "g", [AccountProfile("a", "g", priority=1), AccountProfile("b", "g", priority=2)])
            first, second = Rejected("a"), Adapter("b")
            pooled = PooledCodexAdapter(SimpleNamespace(upstream_model="gpt-5.6-luna"), pool, {"a": resources("a", first), "b": resources("b", second)})
            with self.subTest(stream=stream), self.assertRaises(AuthenticationProviderFailure):
                result = pooled.chat_completions({"messages": []}, stream=stream)
                if stream:
                    list(result)
            self.assertEqual(pool.get("a").state, AccountState.AUTH_ERROR)
            self.assertEqual(second.calls, 0)
            self.assertEqual(pooled.chat_completions({"messages": []})["name"], "b")
            self.assertEqual(first.calls, 1)
            self.assertTrue(all(p.active_turns == 0 for p in pool.profiles))
