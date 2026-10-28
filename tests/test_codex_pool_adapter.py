from __future__ import annotations

import unittest

from lmo.codex_accounts import AccountPool, AccountProfile
from lmo.codex_provider import CodexProviderError, ProviderState
from lmo.codex_runtime import CodexProfileResources, PooledCodexAdapter
from lmo.config import CodexModelRoute


class RateLimited(CodexProviderError):
    code = "rate_limited"


class Adapter:
    def __init__(self, name, *, failure=None):
        self.name = name
        self.failure = failure
        self.calls = 0

    def read_account_state(self):
        return ProviderState(authenticated=True)

    def discover_entitlements(self):
        return ("gpt-5.6-luna",)

    def read_limits(self):
        return ProviderState(authenticated=True, remaining_fraction=1.0)

    def chat_completions(self, request, *, stream=False):
        self.calls += 1
        if self.failure:
            raise self.failure()
        if stream:
            return iter(({"name": self.name},))
        return {"name": self.name, "model": request["model"]}


class FailsBeforeOutput:
    def __iter__(self):
        return self

    def __next__(self):
        raise RateLimited()

    def close(self):
        return None


class LazyRateLimitedAdapter(Adapter):
    def chat_completions(self, request, *, stream=False):
        self.calls += 1
        if stream and self.failure:
            return FailsBeforeOutput()
        if stream:
            return iter(({"name": self.name},))
        return {"name": self.name, "model": request["model"]}


def resources(profile_id, adapter):
    profile = type("Configured", (), {"id": profile_id, "auth_home": "/tmp/unused"})()
    return CodexProfileResources(profile, object(), adapter, object())


class CapacityRacePool(AccountPool):
    """Make the first selected profile lose capacity before reservation."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.raced = False

    def lease(self, selection):
        if not self.raced:
            self.raced = True
            profile = self.get(selection.profile_id)
            profile.active_turns = profile.max_concurrent_turns
        return super().lease(selection)


class UnrelatedLeaseFailurePool(AccountPool):
    def lease(self, selection):
        raise RuntimeError("unrelated lease failure")


class CodexPoolAdapterTests(unittest.TestCase):
    def _route(self):
        return CodexModelRoute("openai-codex/gpt-5.6-luna", "openai-codex", "gpt-5.6-luna", "pool", "openai-codex-service")

    def test_refreshes_selects_leases_and_releases(self):
        pool = AccountPool("pool", "group", (AccountProfile("a", "group"),))
        adapter = Adapter("a")
        pooled = PooledCodexAdapter(self._route(), pool, {"a": resources("a", adapter)})
        result = pooled.chat_completions({"model": "ignored", "messages": []})
        self.assertEqual(result, {"name": "a", "model": "gpt-5.6-luna"})
        self.assertEqual(pool.get("a").active_turns, 0)

    def test_preoutput_rate_limit_moves_to_next_account(self):
        pool = AccountPool("pool", "group", (
            AccountProfile("a", "group", priority=1),
            AccountProfile("b", "group", priority=2),
        ))
        first, second = Adapter("a", failure=RateLimited), Adapter("b")
        pooled = PooledCodexAdapter(self._route(), pool, {
            "a": resources("a", first), "b": resources("b", second),
        })
        self.assertEqual(pooled.chat_completions({"messages": []})["name"], "b")
        self.assertEqual(first.calls, 1)
        self.assertEqual(second.calls, 1)
        self.assertEqual(pool.get("a").active_turns, 0)
        self.assertEqual(pool.get("b").active_turns, 0)

    def test_capacity_race_excludes_first_profile_and_selects_next_deterministically(self):
        pool = CapacityRacePool("pool", "group", (
            AccountProfile("a", "group", priority=1),
            AccountProfile("b", "group", priority=2),
        ))
        first, second = Adapter("a"), Adapter("b")
        pooled = PooledCodexAdapter(self._route(), pool, {
            "a": resources("a", first), "b": resources("b", second),
        })

        self.assertEqual(pooled.chat_completions({"messages": []})["name"], "b")
        self.assertEqual(first.calls, 0)
        self.assertEqual(second.calls, 1)
        self.assertEqual(pool.get("a").active_turns, pool.get("a").max_concurrent_turns)
        self.assertEqual(pool.get("b").active_turns, 0)

    def test_unrelated_lease_failure_is_not_reclassified_as_capacity_race(self):
        pool = UnrelatedLeaseFailurePool("pool", "group", (AccountProfile("a", "group"),))
        adapter = Adapter("a")
        pooled = PooledCodexAdapter(self._route(), pool, {"a": resources("a", adapter)})

        with self.assertRaisesRegex(RuntimeError, "unrelated lease failure"):
            pooled.chat_completions({"messages": []})
        self.assertEqual(adapter.calls, 0)

    def test_stream_holds_lease_until_closed(self):
        pool = AccountPool("pool", "group", (AccountProfile("a", "group"),))
        pooled = PooledCodexAdapter(self._route(), pool, {"a": resources("a", Adapter("a"))})
        stream = pooled.chat_completions({"messages": []}, stream=True)
        self.assertEqual(pool.get("a").active_turns, 1)
        self.assertEqual(list(stream), [{"name": "a"}])
        self.assertEqual(pool.get("a").active_turns, 0)

    def test_stream_preoutput_rate_limit_rolls_to_next_account_on_first_iteration(self):
        pool = AccountPool("pool", "group", (
            AccountProfile("a", "group", priority=1),
            AccountProfile("b", "group", priority=2),
        ))
        first = LazyRateLimitedAdapter("a", failure=RateLimited)
        second = LazyRateLimitedAdapter("b")
        pooled = PooledCodexAdapter(self._route(), pool, {
            "a": resources("a", first), "b": resources("b", second),
        })
        stream = pooled.chat_completions({"messages": []}, stream=True)
        self.assertEqual(pool.get("a").active_turns, 1)
        self.assertEqual(next(stream), {"name": "b"})
        self.assertEqual(pool.get("a").active_turns, 0)
        self.assertEqual(pool.get("b").active_turns, 1)
        stream.close()
        self.assertEqual(pool.get("b").active_turns, 0)
        self.assertEqual(first.calls, 1)
        self.assertEqual(second.calls, 1)


if __name__ == "__main__":
    unittest.main()
