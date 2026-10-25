import threading
import time
import unittest
from unittest.mock import patch

from lmo.codex_accounts import (
    AccountFailure,
    AccountPool,
    AccountProfile,
    AccountState,
    AccountSelector,
    AffinityStore,
    QuotaSnapshot,
    ConversationRebinder,
)


def account(
    profile_id,
    *,
    priority=100,
    entitled=("gpt-5.6-luna",),
    state=AccountState.HEALTHY,
    remaining=1.0,
    active=0,
    capacity=1,
):
    return AccountProfile(
        profile_id=profile_id,
        authorization_group="henry-authorized",
        entitled_models=frozenset(entitled),
        priority=priority,
        state=state,
        quota=QuotaSnapshot(remaining_fraction=remaining),
        active_turns=active,
        max_concurrent_turns=capacity,
    )


class AccountSelectionTests(unittest.TestCase):
    def test_model_entitlement_is_required(self):
        pool = AccountPool("pool", "henry-authorized", [account("a", entitled=())])
        self.assertIsNone(pool.select("gpt-5.6-luna", "trace"))

    def test_rate_limited_account_is_skipped(self):
        pool = AccountPool(
            "pool",
            "henry-authorized",
            [account("a", state=AccountState.RATE_LIMITED), account("b")],
        )
        self.assertEqual(pool.select("gpt-5.6-luna", "trace").profile_id, "b")

    def test_capacity_is_honored(self):
        pool = AccountPool("pool", "henry-authorized", [account("a", active=1)])
        self.assertIsNone(pool.select("gpt-5.6-luna", "trace"))

    def test_priority_then_headroom_then_utilization_order(self):
        pool = AccountPool(
            "pool",
            "henry-authorized",
            [account("slow", priority=100), account("preferred", priority=10, remaining=0.1)],
        )
        self.assertEqual(pool.select("gpt-5.6-luna", "trace").profile_id, "preferred")

    def test_stale_state_refreshes_before_selection(self):
        profile = account("a")
        pool = AccountPool("pool", "henry-authorized", [profile], state_ttl_seconds=1)
        pool.mark_stale("a")
        self.assertIsNone(pool.select("gpt-5.6-luna", "trace"))
        self.assertEqual(pool.refresh_count, 0)

    def test_expired_healthy_state_refreshes_before_selection(self):
        current = time.monotonic()
        pool = AccountPool(
            "pool",
            "henry-authorized",
            [account("a")],
            state_ttl_seconds=1,
        )
        pool.update_quota(
            "a",
            QuotaSnapshot(remaining_fraction=1.0, observed_at=current - 10),
        )
        calls = []

        def refresh(_profile):
            calls.append("refresh")
            return {
                "state": "healthy",
                "entitled_models": ["gpt-5.6-luna"],
                "quota": QuotaSnapshot(remaining_fraction=1.0),
            }

        selection = pool.select(
            "gpt-5.6-luna",
            "trace",
            now=current,
            refresh=refresh,
        )
        self.assertIsNotNone(selection)
        self.assertEqual(selection.profile_id, "a")
        self.assertEqual(calls, ["refresh"])
        self.assertEqual(pool.refresh_count, 1)

    def test_unknown_entitlement_is_ineligible(self):
        pool = AccountPool("pool", "henry-authorized", [account("a", entitled=())])
        self.assertEqual(pool.eligible("unknown-model"), ())

    def test_expired_metadata_does_not_hide_an_occupied_eligible_account(self):
        profile = account("a", active=1)
        pool = AccountPool("pool", "henry-authorized", [profile])

        with patch("lmo.codex_accounts.time.monotonic", return_value=1000.0):
            for age in (299.0, 301.0):
                with self.subTest(age=age):
                    profile.last_refresh = 1000.0 - age
                    status = pool.exhaustion_status("gpt-5.6-luna")
                    self.assertEqual(status.status_code, 429)
                    self.assertEqual(status.reason, "accounts_busy")

    def test_metadata_refresh_never_runs_for_an_active_profile(self):
        profile = account("a", active=1)
        pool = AccountPool("pool", "henry-authorized", [profile])
        calls = []

        self.assertFalse(pool.refresh("a", lambda _profile: calls.append(1)))
        self.assertEqual(calls, [])

    def test_expired_metadata_busy_classification_keeps_other_restrictions(self):
        cases = (
            (AccountProfile("auth", "henry-authorized", entitled_models={"gpt-5.6-luna"}, state=AccountState.AUTH_ERROR, active_turns=1), "no_eligible_account"),
            (AccountProfile("stale", "henry-authorized", entitled_models={"gpt-5.6-luna"}, active_turns=1, stale=True), "no_eligible_account"),
            (account("quota", active=1, remaining=0.0), "all_accounts_rate_limited"),
            (AccountProfile("tools", "henry-authorized", entitled_models={"gpt-5.6-luna"}, active_turns=1, tools_disabled=False), "no_eligible_account"),
            (AccountProfile("model", "henry-authorized", entitled_models=(), active_turns=1), "no_eligible_account"),
            (AccountProfile("authorization", "henry-authorized", entitled_models={"gpt-5.6-luna"}, active_turns=1), "no_eligible_account"),
        )
        pool = AccountPool("pool", "henry-authorized", [cases[0][0]])
        for profile, expected_reason in cases:
            with self.subTest(profile=profile.profile_id):
                if profile.profile_id != cases[0][0].profile_id:
                    pool = AccountPool("pool-" + profile.profile_id, "henry-authorized", [profile])
                profile.last_refresh = 699.0
                if profile.profile_id == "authorization":
                    profile.authorization_group = "other-group"
                with patch("lmo.codex_accounts.time.monotonic", return_value=1000.0):
                    self.assertEqual(pool.exhaustion_status("gpt-5.6-luna").reason, expected_reason)


class AffinityTests(unittest.TestCase):
    def test_conversation_remains_on_eligible_sticky_account(self):
        affinity = AffinityStore(ttl_seconds=300)
        affinity.bind("principal-a", "conversation-a", "a", "thread-a", "gpt-5.6-luna")
        self.assertEqual(
            affinity.get("principal-a", "conversation-a").profile_id,
            "a",
        )

    def test_affinity_is_principal_bound(self):
        affinity = AffinityStore(ttl_seconds=300)
        affinity.bind("principal-a", "conversation-a", "a", "thread-a", "gpt-5.6-luna")
        self.assertIsNone(affinity.get("principal-b", "conversation-a"))
        self.assertNotIn("principal-a", repr(affinity.snapshot()))
        self.assertNotIn("conversation-a", repr(affinity.snapshot()))

    def test_account_lease_releases_on_exception(self):
        pool = AccountPool("pool", "henry-authorized", [account("a")])
        selection = pool.select("gpt-5.6-luna", "trace")
        with self.assertRaises(RuntimeError):
            with pool.lease(selection):
                raise RuntimeError("boom")
        self.assertEqual(pool.get("a").active_turns, 0)

    def test_lease_revalidates_full_selection_after_refresh_race(self):
        pool = AccountPool("pool", "henry-authorized", [account("a")])
        selection = pool.select("gpt-5.6-luna", "trace")
        self.assertIsNotNone(selection)

        # Deterministically model an entitlement refresh completing after
        # select() but before lease(). The old lease implementation passed a
        # sentinel model and then ignored that failed check, reserving an
        # account that no longer entitled the requested model.
        self.assertTrue(
            pool.refresh("a", lambda _profile: {
                "state": "healthy",
                "entitled_models": [],
            })
        )
        with self.assertRaisesRegex(RuntimeError, "account lease unavailable"):
            pool.lease(selection)
        self.assertEqual(pool.get("a").active_turns, 0)

    def test_lease_revalidates_quota_after_selection_race(self):
        pool = AccountPool("pool", "henry-authorized", [account("a")])
        selection = pool.select("gpt-5.6-luna", "trace")
        self.assertIsNotNone(selection)

        pool.update_quota("a", QuotaSnapshot(remaining_fraction=0.0))
        with self.assertRaisesRegex(RuntimeError, "account lease unavailable"):
            pool.lease(selection)
        self.assertEqual(pool.get("a").active_turns, 0)

    def test_typed_revoked_failure_disables_account(self):
        pool = AccountPool("pool", "henry-authorized", [account("a")])
        pool.record_failure("a", AccountFailure.REVOKED)
        self.assertEqual(pool.get("a").state, AccountState.AUTH_ERROR)

    def test_refresh_is_singleflight(self):
        pool = AccountPool("pool", "henry-authorized", [account("a")])
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def refresh(_profile):
            calls.append(1)
            entered.set()
            release.wait(1)
            return {"state": "healthy", "entitled_models": ["gpt-5.6-luna"]}

        threads = [
            threading.Thread(target=pool.refresh, args=("a", refresh)) for _ in range(2)
        ]
        for thread in threads:
            thread.start()
        entered.wait(1)
        release.set()
        for thread in threads:
            thread.join(1)
        self.assertEqual(len(calls), 1)

    def test_refresh_follower_and_late_owner_respect_deadline(self):
        profile = account("a")
        pool = AccountPool("pool", "henry-authorized", [profile])
        clock = [100.0]

        class WaitingEvent:
            def __init__(self, clock):
                self.clock = clock
                self.timeout = None

            def wait(self, timeout):
                self.timeout = timeout
                self.clock[0] = 100.5
                return False

        event = WaitingEvent(clock)
        pool._refreshing["a"] = event
        with patch("lmo.codex_accounts.time.monotonic", side_effect=lambda: clock[0]):
            self.assertFalse(pool.refresh("a", lambda _profile: {}, deadline=100.5))
        self.assertEqual(event.timeout, 0.5)
        pool._refreshing.pop("a", None)

        profile.last_refresh = 99.0
        clock[0] = 100.0
        calls = []

        def late_refresh(_profile):
            calls.append(1)
            clock[0] = 101.0
            return {"state": "healthy", "entitled_models": ["gpt-5.6-luna"]}

        with patch("lmo.codex_accounts.time.monotonic", side_effect=lambda: clock[0]):
            self.assertFalse(pool.refresh("a", late_refresh, deadline=100.5))
        self.assertEqual(calls, [1])
        self.assertEqual(profile.last_refresh, 99.0)
        self.assertEqual(profile.entitled_models, frozenset({"gpt-5.6-luna"}))

    def test_max_entries_is_bounded(self):
        with self.assertRaises(ValueError):
            AffinityStore(max_entries=0)
        with self.assertRaises(ValueError):
            AffinityStore(max_entries=10_001)
        store = AffinityStore(max_entries=10_000)
        for index in range(10_000):
            self.assertTrue(
                store.bind("principal-" + str(index), "conversation", "a", "thread", "model")
            )
        self.assertEqual(len(store.snapshot()), 10_000)

    def test_bind_prunes_all_expired_records_globally(self):
        now = [0.0]
        store = AffinityStore(ttl_seconds=1, max_entries=2, monotonic=lambda: now[0])
        store.bind("p1", "c1", "a", "t1", "model")
        store.bind("p2", "c2", "a", "t2", "model")
        now[0] = 2.0
        self.assertTrue(store.bind("p3", "c3", "a", "t3", "model"))
        self.assertEqual(len(store.snapshot()), 1)

    def test_get_and_snapshot_prune_expired_records_globally(self):
        now = [0.0]
        store = AffinityStore(ttl_seconds=1, max_entries=3, monotonic=lambda: now[0])
        for index in range(3):
            store.bind("p" + str(index), "c", "a", "t", "model")
        now[0] = 2.0
        self.assertIsNone(store.get("p0", "c"))
        self.assertEqual(store.snapshot(), ())

    def test_live_capacity_denies_bind_without_eviction(self):
        store = AffinityStore(max_entries=1)
        self.assertTrue(store.bind("p1", "c1", "a", "t1", "model"))
        self.assertFalse(store.bind("p2", "c2", "a", "t2", "model"))
        self.assertIsNone(store.get("p2", "c2"))
        self.assertEqual(store.get("p1", "c1").thread_id, "t1")

    def test_affinity_components_are_bounded_and_typed(self):
        store = AffinityStore()
        with self.assertRaises(ValueError):
            store.bind("", "c", "a", "t", "model")
        with self.assertRaises(ValueError):
            store.bind("p" * 257, "c", "a", "t", "model")
        with self.assertRaises(ValueError):
            store.bind("p", "c", "a", "t", "m" * 257)
        self.assertFalse(store.bind("p", "c", "a", "t", "model", now="not-a-clock"))

    def test_clock_exceptions_fail_closed_without_leaking_text(self):
        def broken_clock():
            raise RuntimeError("clock-secret")

        store = AffinityStore(monotonic=broken_clock)
        self.assertFalse(store.bind("p", "c", "a", "t", "model"))
        self.assertIsNone(store.get("p", "c"))
        self.assertEqual(store.snapshot(), ())
        self.assertNotIn("clock-secret", repr(store))

    def test_non_finite_and_non_numeric_clocks_fail_closed(self):
        for clock in (lambda: float("nan"), lambda: "not-a-clock"):
            store = AffinityStore(monotonic=clock)
            self.assertFalse(store.bind("p", "c", "a", "t", "model"))
            self.assertIsNone(store.get("p", "c"))
            self.assertEqual(store.snapshot(), ())

    def test_preoutput_quota_rejection_may_rebind(self):
        pool = AccountPool("pool", "henry-authorized", [account("a"), account("b")])
        affinity = AffinityStore()
        affinity.bind("p", "c", "a", "thread-a", "gpt-5.6-luna")
        pool.record_failure("a", AccountFailure.RATE_LIMITED)
        decision = ConversationRebinder(pool, affinity).rebind(
            "p", "c", "gpt-5.6-luna", {"messages": [{"role": "user", "content": "hi"}]},
            prior_profile_id="a", quota_rejected=True,
        )
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.continuity, "reconstructed")
        self.assertEqual(affinity.get("p", "c").profile_id, "b")

    def test_rebind_creates_new_thread_from_full_history(self):
        pool = AccountPool("pool", "henry-authorized", [account("a"), account("b")])
        affinity = AffinityStore()
        affinity.bind("p", "c", "a", "thread-a", "gpt-5.6-luna")
        decision = ConversationRebinder(
            pool, affinity, thread_factory=lambda profile, model, history: "thread-b"
        ).rebind(
            "p", "c", "gpt-5.6-luna", {"messages": [{"role": "user", "content": "hi"}]},
            prior_profile_id="a", quota_rejected=True,
        )
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.thread_id, "thread-b")

    def test_rebind_without_full_history_returns_409(self):
        pool = AccountPool("pool", "henry-authorized", [account("a"), account("b")])
        decision = ConversationRebinder(pool, AffinityStore()).rebind(
            "p", "c", "gpt-5.6-luna", {"previous_response_id": "opaque-only"},
            prior_profile_id="a", quota_rejected=True,
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.status_code, 409)

    def test_output_or_tool_execution_prevents_rebind(self):
        pool = AccountPool("pool", "henry-authorized", [account("a"), account("b")])
        rebinder = ConversationRebinder(pool, AffinityStore())
        for flags in (
            {"upstream_output_seen": True},
            {"tool_output_seen": True},
            {"tool_execution_started": True},
        ):
            decision = rebinder.rebind(
                "p", "c", "gpt-5.6-luna", {"messages": [{"role": "user", "content": "hi"}]},
                prior_profile_id="a", quota_rejected=True, **flags,
            )
            self.assertFalse(decision.allowed)

    def test_reconstructed_continuity_is_traced_and_headered(self):
        pool = AccountPool("pool", "henry-authorized", [account("a"), account("b")])
        decision = ConversationRebinder(pool, AffinityStore()).rebind(
            "p", "c", "gpt-5.6-luna", {"messages": [{"role": "user", "content": "hi"}]},
            prior_profile_id="a", quota_rejected=True,
        )
        self.assertEqual(decision.continuity, "reconstructed")
        self.assertEqual(decision.headers["X-Citadel-Continuity"], "reconstructed")


class AccountExhaustionTests(unittest.TestCase):
    def test_account_returns_after_reset_and_refresh(self):
        profile = account("a", state=AccountState.RATE_LIMITED, remaining=0.0)
        pool = AccountPool("pool", "henry-authorized", [profile])
        self.assertIsNone(pool.select("gpt-5.6-luna", "trace"))
        self.assertTrue(pool.refresh("a", lambda _p: {"state": "healthy", "entitled_models": ["gpt-5.6-luna"], "quota": QuotaSnapshot(1.0)}))
        self.assertEqual(pool.select("gpt-5.6-luna", "trace").profile_id, "a")

    def test_all_rate_limited_returns_deterministic_429(self):
        pool = AccountPool("pool", "henry-authorized", [account("a", state=AccountState.RATE_LIMITED), account("b", state=AccountState.RATE_LIMITED)])
        self.assertEqual(pool.exhaustion_status("gpt-5.6-luna").status_code, 429)

    def test_all_unavailable_returns_deterministic_503(self):
        pool = AccountPool("pool", "henry-authorized", [account("a", state=AccountState.UNAVAILABLE)])
        self.assertEqual(pool.exhaustion_status("gpt-5.6-luna").status_code, 503)

    def test_configured_api_fallback_runs_before_exhaustion(self):
        pool = AccountPool("pool", "henry-authorized", [account("a", state=AccountState.RATE_LIMITED)])
        result = pool.select_with_fallback("gpt-5.6-luna", "trace", lambda: {"provider": "openai"})
        self.assertEqual(result, {"provider": "openai"})


if __name__ == "__main__":
    unittest.main()
