"""Regression tests: Codex pool failover under metadata-refresh starvation.

Incident 2026-10-26: one sick account (rate-limited, unresponsive app-server)
consumed the whole 30s capacity window during sequential metadata refresh, so
healthy accounts were never refreshed and the pool served 429
all_accounts_rate_limited until a manual restart.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from lmo.codex_accounts import AccountPool, AccountProfile, AccountState, QuotaSnapshot
from lmo.codex_runtime import CodexProfileResources, PooledCodexAdapter

MODEL = "gpt-6.1-sol"
ORDER = []
CLOCK = [1000.0]


class MetadataAdapter:
    """Deadline-aware metadata adapter emulating bounded app-server RPCs."""

    def __init__(self, name, *, spend=0.5, fail=False):
        self.name = name
        self.spend = spend
        self.fail = fail
        self.budgets = []

    def read_profile_metadata(self, *, reset_transport=False, deadline=None):
        ORDER.append(self.name)
        base = CLOCK[0]
        available = None if deadline is None else deadline - base
        if available is not None:
            self.budgets.append(available)
        if self.fail or (available is not None and self.spend > available):
            if available is not None:
                CLOCK[0] = base + max(available, 0.0)
            raise RuntimeError("app-server response timed out")
        CLOCK[0] = base + self.spend
        return (
            SimpleNamespace(authenticated=True),
            (MODEL,),
            SimpleNamespace(remaining_fraction=0.9, reset_at=None),
        )

    def chat_completions(self, request, *, stream=False):
        ORDER.append(self.name + ":chat")
        return {"model": MODEL, "ok": True, "account": self.name}


def resources(profile_id, adapter):
    profile = type("Configured", (), {"id": profile_id, "auth_home": "/tmp/unused"})()
    return CodexProfileResources(profile, object(), adapter, object())


class PoolFailoverTests(unittest.TestCase):
    def setUp(self):
        ORDER.clear()
        CLOCK[0] = 1000.0

    def build(self, *, sick_spend=40.0, healthy_spend=0.5):
        curacel = AccountProfile("curacel", "g", priority=1,
                                 state=AccountState.RATE_LIMITED,
                                 entitled_models=frozenset({MODEL}),
                                 quota=QuotaSnapshot(0.0),
                                 last_refresh=CLOCK[0] - 400)
        personal = AccountProfile("personal", "g", priority=2,
                                  entitled_models=frozenset({MODEL}),
                                  quota=QuotaSnapshot(0.9),
                                  last_refresh=CLOCK[0] - 400)
        herald = AccountProfile("herald", "g", priority=3,
                                entitled_models=frozenset({MODEL}),
                                quota=QuotaSnapshot(0.9),
                                last_refresh=CLOCK[0] - 400)
        pool = AccountPool("p", "g", [curacel, personal, herald], state_ttl_seconds=300)
        adapters = {
            "curacel": MetadataAdapter("curacel", spend=sick_spend),
            "personal": MetadataAdapter("personal", spend=healthy_spend),
            "herald": MetadataAdapter("herald", spend=healthy_spend),
        }
        route = SimpleNamespace(upstream_model=MODEL)
        pooled = PooledCodexAdapter(route, pool,
                                    {k: resources(k, v) for k, v in adapters.items()})
        return pool, adapters, pooled

    def test_sick_account_cannot_starve_healthy_metadata_refresh(self):
        pool, adapters, pooled = self.build()
        with patch("lmo.codex_runtime.time.monotonic", side_effect=lambda: CLOCK[0]), \
             patch("lmo.codex_accounts.time.monotonic", side_effect=lambda: CLOCK[0]):
            result = pooled.chat_completions({"messages": []})
        self.assertTrue(result["ok"])
        self.assertIn(result["account"], {"personal", "herald"})
        healthy_index = min(ORDER.index("personal"), ORDER.index("herald"))
        self.assertLess(healthy_index, ORDER.index("curacel"))
        for name in ("personal", "herald"):
            self.assertGreaterEqual(min(adapters[name].budgets), 4.0)
        self.assertLessEqual(
            max(adapters["curacel"].budgets),
            PooledCodexAdapter.METADATA_SLICE_SECONDS + 0.001,
        )

    def test_healthy_state_profiles_refresh_before_sick_states(self):
        pool, adapters, pooled = self.build(sick_spend=0.1)
        with patch("lmo.codex_runtime.time.monotonic", side_effect=lambda: CLOCK[0]), \
             patch("lmo.codex_accounts.time.monotonic", side_effect=lambda: CLOCK[0]):
            pooled.chat_completions({"messages": []})
        self.assertEqual(ORDER[:3], ["personal", "herald", "curacel"])

    def test_single_sick_account_pool_still_fails_bounded(self):
        profile = AccountProfile("only", "g", state=AccountState.UNAVAILABLE,
                                 entitled_models=frozenset({MODEL}),
                                 last_refresh=CLOCK[0] - 400)
        pool = AccountPool("p", "g", [profile], state_ttl_seconds=300)
        adapter = MetadataAdapter("only", spend=40.0)
        pooled = PooledCodexAdapter(SimpleNamespace(upstream_model=MODEL), pool,
                                    {"only": resources("only", adapter)})
        with patch("lmo.codex_runtime.time.monotonic", side_effect=lambda: CLOCK[0]), \
             patch("lmo.codex_accounts.time.monotonic", side_effect=lambda: CLOCK[0]):
            with self.assertRaises(RuntimeError):
                pooled.chat_completions({"messages": []})
        self.assertLessEqual(max(adapter.budgets),
                             PooledCodexAdapter.METADATA_SLICE_SECONDS + 0.001)


if __name__ == "__main__":
    unittest.main()
