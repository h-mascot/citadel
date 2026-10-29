from __future__ import annotations

from pathlib import Path
import time
import unittest
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

from lmo.codex_provider import CodexProviderAdapter, CodexProviderError
from lmo.codex_runtime import (
    CodexProfileResources,
    CodexRuntime,
    PooledCodexAdapter,
    UnsupportedCodexTransport,
    create_codex_runtime,
)
from lmo.codex_accounts import AccountPool, AccountProfile, AccountState, QuotaSnapshot
from lmo.config import (
    CodexAccountPool,
    CodexProfile,
    CodexProviderConfig,
    CodexModelRoute,
    CodexTransport,
)


def profile(
    profile_id: str = "luna-a",
    *,
    enabled: bool = True,
    containment_verified: bool = False,
    kind: str = "stdio",
    auth_home: Path | None = None,
) -> CodexProfile:
    if auth_home is None:
        auth_home = Path(f"/Users/enterprise/.codex/accounts/{profile_id}")
    transport = (
        CodexTransport(
            kind="stdio",
            argv=("/Users/enterprise/.local/bin/codex", "app-server"),
            cwd=Path(f"/Users/enterprise/.codex/runtime/{profile_id}"),
        )
        if kind == "stdio"
        else CodexTransport(kind=kind, socket_path=Path(f"/tmp/{profile_id}.sock"))
    )
    return CodexProfile(
        id=profile_id,
        authorization_group="henry-authorized",
        auth_home=auth_home,
        transport=transport,
        enabled=enabled,
        containment_verified=containment_verified,
        priority=7,
        max_concurrent_turns=3,
    )


def provider(
    *,
    enabled: bool = True,
    profiles: tuple[CodexProfile, ...] = (),
    pools: tuple[CodexAccountPool, ...] = (),
    models: tuple[CodexModelRoute, ...] = (),
) -> CodexProviderConfig:
    profile_values = profiles or (profile(),)
    return CodexProviderConfig(
        kind="codex_app_server",
        profiles={item.id: item for item in profile_values},
        account_pools={item.id: item for item in pools},
        models={item.id: item for item in models},
        enabled=enabled,
    )


class RecordingTransport:
    instances: list["RecordingTransport"] = []

    def __init__(self, argv, **kwargs):
        self.argv = tuple(argv)
        self.kwargs = kwargs
        self.notifications = ({"type": "profile.ready"},)
        self.drain_calls = 0
        self.close_calls = 0
        type(self).instances.append(self)

    def drain_notifications(self):
        self.drain_calls += 1
        notifications = self.notifications
        self.notifications = ()
        return notifications

    def close(self):
        self.close_calls += 1


class RecordingAdapter:
    instances: list["RecordingAdapter"] = []

    def __init__(self, transport, **kwargs):
        self.transport = transport
        self.kwargs = kwargs
        type(self).instances.append(self)


class RecordingPool:
    instances: list["RecordingPool"] = []

    def __init__(self, pool_id, authorization_group, profiles, **kwargs):
        self.pool_id = pool_id
        self.authorization_group = authorization_group
        self.profiles = tuple(profiles)
        self.kwargs = kwargs
        type(self).instances.append(self)


class PooledCodexAdapterTests(unittest.TestCase):
    def test_refreshes_expired_profile_before_selection(self):
        model = "gpt-6-astra"
        profile = AccountProfile(
            profile_id="personal",
            authorization_group="henry-authorized",
            entitled_models=frozenset({model}),
        )
        now = time.monotonic()
        pool = AccountPool(
            "pool",
            "henry-authorized",
            [profile],
            state_ttl_seconds=1,
        )
        pool.update_quota(
            profile.profile_id,
            QuotaSnapshot(remaining_fraction=1.0, observed_at=now - 10),
        )

        class FakeProvider:
            def __init__(self):
                self.refresh_calls = 0

            def read_account_state(self):
                self.refresh_calls += 1
                return SimpleNamespace(authenticated=True)

            def discover_entitlements(self):
                return (model,)

            def read_limits(self):
                return SimpleNamespace(remaining_fraction=1.0, reset_at=None)

            def chat_completions(self, request, *, stream=False):
                return {"choices": [{"message": {"content": "ok"}}]}

        provider = FakeProvider()
        route = SimpleNamespace(upstream_model=model)
        resources = cast(
            dict[str, CodexProfileResources],
            {"personal": SimpleNamespace(adapter=provider)},
        )
        adapter = PooledCodexAdapter(route, pool, resources)

        response = adapter.chat_completions({"model": model})

        self.assertEqual(response["choices"][0]["message"]["content"], "ok")
        self.assertEqual(provider.refresh_calls, 1)

    def test_initial_snapshot_without_deadline_remains_compatible(self):
        model = "gpt-6-astra"
        account = AccountProfile(
            profile_id="personal",
            authorization_group="henry-authorized",
            entitled_models=frozenset({model}),
            last_refresh=0.0,
        )
        pool = AccountPool("pool", "henry-authorized", [account], state_ttl_seconds=1)

        class SnapshotProvider:
            def __init__(self):
                self.calls = []
                self.chat_calls = 0

            def read_profile_metadata(self, *, reset_transport=False):
                self.calls.append(reset_transport)
                return (
                    SimpleNamespace(authenticated=True),
                    (model,),
                    SimpleNamespace(remaining_fraction=1.0, reset_at=None),
                )

            def chat_completions(self, request, *, stream=False):
                self.chat_calls += 1
                return {"choices": [{"message": {"content": "ok"}}]}

        fake = SnapshotProvider()
        adapter = PooledCodexAdapter(
            SimpleNamespace(upstream_model=model),
            pool,
            {"personal": SimpleNamespace(adapter=fake)},
        )
        clock = [301.0]
        with (
            patch("lmo.codex_runtime.time.monotonic", side_effect=lambda: clock[0]),
            patch("lmo.codex_accounts.time.monotonic", side_effect=lambda: clock[0]),
        ):
            response = adapter.chat_completions({"model": model})

        self.assertEqual(response["choices"][0]["message"]["content"], "ok")
        self.assertEqual(fake.calls, [False])
        self.assertEqual(fake.chat_calls, 1)

    def test_initial_refresh_follower_uses_original_capacity_budget(self):
        model = "gpt-6-astra"
        account = AccountProfile(
            profile_id="personal",
            authorization_group="henry-authorized",
            entitled_models=frozenset({model}),
            last_refresh=0.0,
        )
        pool = AccountPool("pool", "henry-authorized", [account], state_ttl_seconds=1)
        clock = [100.0]

        class WaitingEvent:
            def __init__(self):
                self.timeout = None

            def wait(self, timeout):
                self.timeout = timeout
                clock[0] += timeout
                return False

        event = WaitingEvent()
        pool._refreshing[account.profile_id] = event

        class FakeProvider:
            def __init__(self):
                self.chat_calls = 0

            def chat_completions(self, request, *, stream=False):
                self.chat_calls += 1
                return {"choices": [{"message": {"content": "must-not-run"}}]}

        fake = FakeProvider()
        adapter = PooledCodexAdapter(
            SimpleNamespace(upstream_model=model),
            pool,
            {"personal": SimpleNamespace(adapter=fake)},
        )
        adapter.CAPACITY_WAIT_SECONDS = 0.2
        with (
            patch("lmo.codex_runtime.time.monotonic", side_effect=lambda: clock[0]),
            patch("lmo.codex_accounts.time.monotonic", side_effect=lambda: clock[0]),
        ):
            with self.assertRaisesRegex(RuntimeError, "no_eligible_account"):
                adapter.chat_completions({"model": model})

        self.assertLessEqual(event.timeout, 0.2 + 1e-9)
        self.assertEqual(clock[0], 100.2)
        self.assertEqual(fake.chat_calls, 0)

    def test_expired_initial_legacy_refresh_skips_callbacks_and_turn(self):
        model = "gpt-6-astra"
        account = AccountProfile(
            profile_id="personal",
            authorization_group="henry-authorized",
            entitled_models=frozenset({model}),
            last_refresh=0.0,
        )
        pool = AccountPool("pool", "henry-authorized", [account], state_ttl_seconds=1)

        class LegacyProvider:
            def __init__(self):
                self.metadata_calls = []
                self.chat_calls = 0

            def read_account_state(self):
                self.metadata_calls.append("account")
                return SimpleNamespace(authenticated=True)

            def discover_entitlements(self):
                self.metadata_calls.append("models")
                return (model,)

            def read_limits(self):
                self.metadata_calls.append("limits")
                return SimpleNamespace(remaining_fraction=1.0, reset_at=None)

            def chat_completions(self, request, *, stream=False):
                self.chat_calls += 1
                return {"choices": [{"message": {"content": "must-not-run"}}]}

        fake = LegacyProvider()
        adapter = PooledCodexAdapter(
            SimpleNamespace(upstream_model=model),
            pool,
            {"personal": SimpleNamespace(adapter=fake)},
        )
        with (
            patch("lmo.codex_runtime.time.monotonic", return_value=101.0),
            patch("lmo.codex_accounts.time.monotonic", return_value=101.0),
        ):
            with self.assertRaisesRegex(RuntimeError, "no_eligible_account"):
                adapter._open_stream({"model": model}, "trace", capacity_deadline=100.0)

        self.assertEqual(fake.metadata_calls, [])
        self.assertEqual(fake.chat_calls, 0)

    def test_busy_expired_profile_refreshes_after_idle_within_admission_deadline(self):
        model = "gpt-6-astra"
        account = AccountProfile(
            profile_id="personal",
            authorization_group="henry-authorized",
            entitled_models=frozenset({model}),
            active_turns=1,
            last_refresh=0.0,
        )
        pool = AccountPool("pool", "henry-authorized", [account], state_ttl_seconds=300)

        class FakeProvider:
            def __init__(self):
                self.metadata_calls = []
                self.chat_calls = 0

            def read_profile_metadata(self, *, reset_transport=False, deadline=None):
                self.metadata_calls.append((account.active_turns, deadline))
                return (
                    SimpleNamespace(authenticated=True),
                    (model,),
                    SimpleNamespace(remaining_fraction=1.0, reset_at=None),
                )

            def chat_completions(self, request, *, stream=False):
                self.chat_calls += 1
                return {"choices": [{"message": {"content": "ok"}}]}

        fake = FakeProvider()
        adapter = PooledCodexAdapter(
            SimpleNamespace(upstream_model=model),
            pool,
            {"personal": SimpleNamespace(adapter=fake)},
        )
        clock = [301.0]

        def release_on_poll(_version, seconds):
            account.active_turns = 0
            clock[0] += seconds

        with (
            patch("lmo.codex_runtime.time.monotonic", side_effect=lambda: clock[0]),
            patch("lmo.codex_accounts.time.monotonic", side_effect=lambda: clock[0]),
            patch.object(pool, "wait_for_change", side_effect=release_on_poll),
        ):
            response = adapter.chat_completions({"model": model})

        self.assertEqual(response["choices"][0]["message"]["content"], "ok")
        self.assertEqual(fake.chat_calls, 1)
        self.assertEqual(fake.metadata_calls, [(0, 309.1)])

    def test_legacy_metadata_is_not_polled_during_wait(self):
        model = "gpt-6-astra"
        account = AccountProfile(
            profile_id="personal",
            authorization_group="henry-authorized",
            entitled_models=frozenset({model}),
            active_turns=1,
            last_refresh=0.0,
        )
        pool = AccountPool("pool", "henry-authorized", [account], state_ttl_seconds=300)

        class LegacyProvider:
            def __init__(self):
                self.metadata_calls = []
                self.chat_calls = 0

            def read_account_state(self):
                self.metadata_calls.append("account")
                return SimpleNamespace(authenticated=True)

            def discover_entitlements(self):
                self.metadata_calls.append("models")
                return (model,)

            def read_limits(self):
                self.metadata_calls.append("limits")
                return SimpleNamespace(remaining_fraction=1.0, reset_at=None)

            def chat_completions(self, request, *, stream=False):
                self.chat_calls += 1
                return {"choices": [{"message": {"content": "must-not-run"}}]}

        fake = LegacyProvider()
        adapter = PooledCodexAdapter(
            SimpleNamespace(upstream_model=model),
            pool,
            {"personal": SimpleNamespace(adapter=fake)},
        )
        adapter.CAPACITY_WAIT_SECONDS = 0.2
        clock = [301.0]

        def release_on_poll(_version, seconds):
            account.active_turns = 0
            clock[0] += seconds

        with (
            patch("lmo.codex_runtime.time.monotonic", side_effect=lambda: clock[0]),
            patch("lmo.codex_accounts.time.monotonic", side_effect=lambda: clock[0]),
            patch.object(pool, "wait_for_change", side_effect=release_on_poll),
        ):
            with self.assertRaisesRegex(RuntimeError, "no_eligible_account"):
                adapter.chat_completions({"model": model})

        self.assertEqual(fake.metadata_calls, [])
        self.assertEqual(fake.chat_calls, 0)
        self.assertEqual(account.state, AccountState.HEALTHY)

    def test_late_initial_metadata_success_does_not_start_turn(self):
        model = "gpt-6-astra"
        account = AccountProfile(
            profile_id="personal",
            authorization_group="henry-authorized",
            entitled_models=frozenset({model}),
            last_refresh=0.0,
        )
        pool = AccountPool("pool", "henry-authorized", [account], state_ttl_seconds=1)
        clock = [100.0]

        class LateProvider:
            def __init__(self):
                self.deadlines = []
                self.chat_calls = 0

            def read_profile_metadata(self, *, reset_transport=False, deadline=None):
                self.deadlines.append(deadline)
                clock[0] = 110.001
                return (
                    SimpleNamespace(authenticated=True),
                    (model,),
                    SimpleNamespace(remaining_fraction=1.0, reset_at=None),
                )

            def chat_completions(self, request, *, stream=False):
                self.chat_calls += 1
                return {"choices": [{"message": {"content": "must-not-run"}}]}

        fake = LateProvider()
        adapter = PooledCodexAdapter(
            SimpleNamespace(upstream_model=model),
            pool,
            {"personal": SimpleNamespace(adapter=fake)},
        )
        adapter.CAPACITY_WAIT_SECONDS = 10.0
        with (
            patch("lmo.codex_runtime.time.monotonic", side_effect=lambda: clock[0]),
            patch("lmo.codex_accounts.time.monotonic", side_effect=lambda: clock[0]),
        ):
            with self.assertRaisesRegex(RuntimeError, "no_eligible_account"):
                adapter.chat_completions({"model": model})

        self.assertEqual(fake.deadlines, [108.0])
        self.assertEqual(fake.chat_calls, 0)
        self.assertEqual(account.last_refresh, 0.0)

    def test_zero_wait_uses_fresh_cached_profile_without_metadata(self):
        model = "gpt-6-astra"
        account = AccountProfile(
            profile_id="personal",
            authorization_group="henry-authorized",
            entitled_models=frozenset({model}),
            last_refresh=100.0,
        )
        pool = AccountPool("pool", "henry-authorized", [account], state_ttl_seconds=300)

        class FreshProvider:
            def __init__(self):
                self.metadata_calls = 0
                self.chat_calls = 0

            def read_profile_metadata(self, **_kwargs):
                self.metadata_calls += 1
                raise AssertionError("fresh cached selection must not refresh metadata")

            def chat_completions(self, request, *, stream=False):
                self.chat_calls += 1
                return {"choices": [{"message": {"content": "ok"}}]}

        fake = FreshProvider()
        adapter = PooledCodexAdapter(
            SimpleNamespace(upstream_model=model),
            pool,
            {"personal": SimpleNamespace(adapter=fake)},
        )
        adapter.CAPACITY_WAIT_SECONDS = 0
        with (
            patch("lmo.codex_runtime.time.monotonic", return_value=100.0),
            patch("lmo.codex_accounts.time.monotonic", return_value=100.0),
        ):
            response = adapter.chat_completions({"model": model})

        self.assertEqual(response["choices"][0]["message"]["content"], "ok")
        self.assertEqual(fake.metadata_calls, 0)
        self.assertEqual(fake.chat_calls, 1)

    def test_lease_crossing_positive_deadline_releases_capacity_and_circuit(self):
        from lmo.failover_circuit import CircuitKey, CircuitRegistry

        model = "gpt-6-astra"
        account = AccountProfile(
            profile_id="personal",
            authorization_group="henry-authorized",
            entitled_models=frozenset({model}),
            last_refresh=100.0,
        )
        clock = [100.0]
        circuit = CircuitRegistry(monotonic=lambda: clock[0])
        pool = AccountPool("pool", "henry-authorized", [account], circuit_registry=circuit)

        class ChatProvider:
            def __init__(self):
                self.chat_calls = 0

            def chat_completions(self, request, *, stream=False):
                self.chat_calls += 1
                return {"choices": [{"message": {"content": "must-not-run"}}]}

        fake = ChatProvider()
        adapter = PooledCodexAdapter(
            SimpleNamespace(upstream_model=model),
            pool,
            {"personal": SimpleNamespace(adapter=fake)},
        )
        adapter.CAPACITY_WAIT_SECONDS = 10.0
        original_lease = pool.lease

        def lease_then_expire(selection):
            lease = original_lease(selection)
            clock[0] = 110.001
            return lease

        pool.lease = lease_then_expire
        with (
            patch("lmo.codex_runtime.time.monotonic", side_effect=lambda: clock[0]),
            patch("lmo.codex_accounts.time.monotonic", side_effect=lambda: clock[0]),
        ):
            with self.assertRaisesRegex(RuntimeError, "no_eligible_account"):
                adapter.chat_completions({"model": model})

        self.assertEqual(fake.chat_calls, 0)
        self.assertEqual(account.active_turns, 0)
        circuit_lease = circuit.try_acquire(CircuitKey.account("openai-codex", account.account_hash, model))
        self.assertTrue(circuit_lease.allowed)
        circuit.release(circuit_lease.lease)

    def test_metadata_timeout_is_bounded_and_fails_closed_before_turn(self):
        model = "gpt-6-astra"
        account = AccountProfile(
            profile_id="personal",
            authorization_group="henry-authorized",
            entitled_models=frozenset({model}),
            last_refresh=0.0,
        )
        pool = AccountPool("pool", "henry-authorized", [account], state_ttl_seconds=1)
        clock = [301.0]

        class TimeoutProvider:
            def __init__(self):
                self.deadlines = []
                self.chat_calls = 0

            def read_profile_metadata(self, *, reset_transport=False, deadline=None):
                self.deadlines.append(deadline)
                clock[0] = deadline
                raise CodexProviderError()

            def chat_completions(self, request, *, stream=False):
                self.chat_calls += 1
                return {"choices": [{"message": {"content": "must-not-run"}}]}

        fake = TimeoutProvider()
        adapter = PooledCodexAdapter(
            SimpleNamespace(upstream_model=model),
            pool,
            {"personal": SimpleNamespace(adapter=fake)},
        )

        with (
            patch("lmo.codex_runtime.time.monotonic", side_effect=lambda: clock[0]),
            patch("lmo.codex_accounts.time.monotonic", side_effect=lambda: clock[0]),
        ):
            with self.assertRaisesRegex(RuntimeError, "no_eligible_account"):
                adapter.chat_completions({"model": model})

        self.assertEqual(fake.deadlines, [309.0])
        self.assertEqual(fake.chat_calls, 0)
        self.assertEqual(account.state, AccountState.UNAVAILABLE)


class CodexMetadataDeadlineTests(unittest.TestCase):
    def test_provider_passes_one_absolute_deadline_to_all_metadata_requests(self):
        class DeadlineTransport:
            def __init__(self):
                self.calls = []
                self.auth_home = "/tmp/citadel-test-codex-home"

            def request(self, method, params, *, deadline=None):
                self.calls.append((method, params, deadline))
                if method == "initialize":
                    return {
                        "codexHome": self.auth_home,
                        "platformFamily": "unix",
                        "platformOs": "macos",
                        "userAgent": "codex-test",
                    }
                if method == "account/read":
                    return {"account": {"type": "chatgpt"}}
                if method == "model/list":
                    return {"data": [{"model": "gpt-6-astra"}], "nextCursor": None}
                if method == "account/rateLimits/read":
                    return {"rateLimits": {"primary": {"usedPercent": 25, "resetsAt": 1234}}}
                return {"ok": True}

            def notify(self, method, params, *, deadline=None):
                self.calls.append((method, params, deadline))

        transport = DeadlineTransport()
        deadline = time.monotonic() + 10.0
        state, entitled, limits = CodexProviderAdapter(transport).read_profile_metadata(deadline=deadline)

        self.assertTrue(state.authenticated)
        self.assertEqual(entitled, ("gpt-6-astra",))
        self.assertEqual(limits.remaining_fraction, 0.75)
        self.assertEqual([call[2] for call in transport.calls], [deadline] * 5)


class CodexRuntimeTests(unittest.TestCase):
    def setUp(self):
        RecordingTransport.instances.clear()
        RecordingAdapter.instances.clear()
        RecordingPool.instances.clear()

    def test_disabled_provider_constructs_no_resources_and_closes_idempotently(self):
        def unexpected(*_args, **_kwargs):
            self.fail("disabled runtime constructed a resource")

        runtime = create_codex_runtime(
            provider(enabled=False),
            transport_factory=unexpected,
            adapter_factory=unexpected,
            pool_factory=unexpected,
        )

        self.assertIsInstance(runtime, CodexRuntime)
        self.assertFalse(runtime.enabled)
        self.assertEqual(runtime.profiles, {})
        self.assertEqual(runtime.pools, {})
        self.assertEqual(runtime.close(), {})
        self.assertEqual(runtime.close(), {})

    def test_configured_upstream_budget_reaches_profile_and_transport(self):
        config = SimpleNamespace(openai_codex=provider(), upstream_timeout_seconds=3900.0)
        runtime = create_codex_runtime(config, transport_factory=RecordingTransport, adapter_factory=RecordingAdapter)
        self.addCleanup(runtime.close)
        resource = next(iter(runtime.profiles.values()))
        self.assertEqual(resource.turn_timeout_seconds, 3900.0)
        self.assertEqual(resource.transport.kwargs["turn_timeout"], 3900.0)
        for invalid in (True, 0, float("nan"), float("inf"), 86401):
            config.upstream_timeout_seconds = invalid
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                create_codex_runtime(config, transport_factory=RecordingTransport)

    def test_enabled_stdio_profile_uses_exact_auth_home_and_is_owned(self):
        auth_home = Path("/Users/enterprise/.codex/accounts/luna-a")
        configured = profile(auth_home=auth_home)

        runtime = create_codex_runtime(
            provider(profiles=(configured,)),
            transport_factory=RecordingTransport,
            adapter_factory=RecordingAdapter,
            pool_factory=RecordingPool,
        )

        resources = runtime.profiles["luna-a"]
        transport = resources.transport
        adapter = resources.adapter
        self.assertIs(runtime.resources["luna-a"], resources)
        self.assertEqual(transport.kwargs["auth_home"], auth_home)
        self.assertTrue(transport.kwargs["enabled"])
        self.assertEqual(transport.kwargs["cwd"], configured.transport.cwd)
        self.assertEqual(transport.kwargs["allowed_executables"], (configured.transport.argv[0],))
        self.assertEqual(transport.kwargs["allowed_argv"], (configured.transport.argv,))
        self.assertIs(adapter.transport, transport)
        self.assertEqual(adapter.kwargs["auth_home"], auth_home)
        self.assertFalse(adapter.kwargs["containment_verified"])
        self.assertNotIn("supervisor", adapter.kwargs)
        self.assertEqual(runtime.profile_ids, ("luna-a",))

    def test_verified_containment_is_explicitly_passed_to_adapter_factory(self):
        configured = profile(containment_verified=True)

        create_codex_runtime(
            provider(profiles=(configured,)),
            transport_factory=RecordingTransport,
            adapter_factory=RecordingAdapter,
            pool_factory=RecordingPool,
        )

        self.assertTrue(RecordingAdapter.instances[0].kwargs["containment_verified"])

    def test_enabled_pool_is_constructed_from_configured_profiles(self):
        configured = profile(containment_verified=True)
        account_pool = CodexAccountPool(
            id="henry-codex",
            authorization_group="henry-authorized",
            profiles=(configured.id,),
            enabled=True,
            affinity_ttl_seconds=900,
        )

        runtime = create_codex_runtime(
            provider(profiles=(configured,), pools=(account_pool,)),
            transport_factory=RecordingTransport,
            adapter_factory=RecordingAdapter,
            pool_factory=RecordingPool,
        )

        built = runtime.pools["henry-codex"]
        self.assertEqual(built.pool_id, "henry-codex")
        self.assertEqual(built.authorization_group, "henry-authorized")
        self.assertEqual([item.profile_id for item in built.profiles], [configured.id])
        self.assertEqual(built.profiles[0].priority, configured.priority)
        self.assertEqual(built.profiles[0].max_concurrent_turns, configured.max_concurrent_turns)
        self.assertTrue(built.profiles[0].enabled)
        self.assertEqual(built.kwargs["affinity_ttl_seconds"], 900)

    def test_uncontained_profile_is_never_selectable_from_runtime_pool(self):
        configured = profile(containment_verified=False)
        account_pool = CodexAccountPool(
            id="henry-codex", authorization_group="henry-authorized",
            profiles=(configured.id,), enabled=True,
        )
        route = CodexModelRoute(
            id="openai-codex/gpt-5.6-luna", provider="openai-codex",
            upstream_model="gpt-5.6-luna", account_pool="henry-codex",
            failure_domain="openai-codex-service",
        )
        runtime = create_codex_runtime(
            provider(profiles=(configured,), pools=(account_pool,), models=(route,)),
            transport_factory=RecordingTransport,
            adapter_factory=RecordingAdapter,
            pool_factory=AccountPool,
        )

        built_pool = runtime.pools[account_pool.id]
        built_pool.profiles[0].entitled_models = frozenset({route.upstream_model})
        self.assertFalse(built_pool.profiles[0].enabled)
        self.assertEqual(built_pool.eligible(route.upstream_model), ())
        self.assertIsNone(built_pool.select(route.upstream_model, "trace-uncontained"))
        record = runtime.catalog_records[0]
        self.assertFalse(record["routeable"])
        self.assertFalse(record["healthy"])
        self.assertFalse(record["loaded"])
        self.assertEqual(record["error"], "codex_no_eligible_profile")

    def test_mixed_pool_selects_only_verified_profile(self):
        unsafe = profile("luna-unsafe", containment_verified=False)
        safe = profile("luna-safe", containment_verified=True)
        account_pool = CodexAccountPool(
            id="henry-codex", authorization_group="henry-authorized",
            profiles=(unsafe.id, safe.id), enabled=True,
        )
        route = CodexModelRoute(
            id="openai-codex/gpt-5.6-luna", provider="openai-codex",
            upstream_model="gpt-5.6-luna", account_pool="henry-codex",
            failure_domain="openai-codex-service",
        )
        runtime = create_codex_runtime(
            provider(profiles=(unsafe, safe), pools=(account_pool,), models=(route,)),
            transport_factory=RecordingTransport,
            adapter_factory=RecordingAdapter,
            pool_factory=AccountPool,
        )

        built_pool = runtime.pools[account_pool.id]
        for account in built_pool.profiles:
            account.entitled_models = frozenset({route.upstream_model})
        self.assertEqual(
            [account.profile_id for account in built_pool.eligible(route.upstream_model)],
            [safe.id],
        )
        self.assertEqual(built_pool.select(route.upstream_model, "trace-mixed").profile_id, safe.id)
        record = runtime.catalog_records[0]
        self.assertTrue(record["routeable"])
        self.assertTrue(record["healthy"])
        self.assertTrue(record["loaded"])
        self.assertIsNone(record["error"])

    def test_profile_without_runtime_adapter_is_never_selectable(self):
        configured = profile(containment_verified=True)
        account_pool = CodexAccountPool(
            id="henry-codex", authorization_group="henry-authorized",
            profiles=(configured.id,), enabled=True,
        )
        route = CodexModelRoute(
            id="openai-codex/gpt-5.6-luna", provider="openai-codex",
            upstream_model="gpt-5.6-luna", account_pool="henry-codex",
            failure_domain="openai-codex-service",
        )
        runtime = create_codex_runtime(
            provider(profiles=(configured,), pools=(account_pool,), models=(route,)),
            transport_factory=RecordingTransport,
            adapter_factory=lambda *_args, **_kwargs: None,
            pool_factory=AccountPool,
        )

        built_pool = runtime.pools[account_pool.id]
        built_pool.profiles[0].entitled_models = frozenset({route.upstream_model})
        self.assertFalse(built_pool.profiles[0].enabled)
        self.assertIsNone(built_pool.select(route.upstream_model, "trace-no-adapter"))
        record = runtime.catalog_records[0]
        self.assertFalse(record["routeable"])
        self.assertEqual(record["error"], "codex_no_eligible_profile")

    def test_model_route_exposes_pool_backed_canonical_adapter(self):
        configured = profile(containment_verified=True)
        account_pool = CodexAccountPool(
            id="henry-codex", authorization_group="henry-authorized",
            profiles=(configured.id,), enabled=True,
        )
        route = CodexModelRoute(
            id="openai-codex/gpt-5.6-luna", provider="openai-codex",
            upstream_model="gpt-5.6-luna", account_pool="henry-codex",
            failure_domain="openai-codex-service",
        )
        runtime = create_codex_runtime(
            provider(profiles=(configured,), pools=(account_pool,), models=(route,)),
            transport_factory=RecordingTransport,
            adapter_factory=RecordingAdapter,
            pool_factory=RecordingPool,
        )
        self.assertIn(route.id, runtime.route_adapters)
        self.assertEqual(runtime.route_authorization_groups[route.id], "henry-authorized")
        self.assertEqual(runtime.catalog_records[0]["id"], route.id)
        self.assertEqual(runtime.catalog_records[0]["failure_domain"], "openai-codex-service")

    def test_catalog_keeps_configured_route_but_reports_unavailable_without_verified_profile(self):
        configured = profile(containment_verified=False)
        account_pool = CodexAccountPool(
            id="henry-codex", authorization_group="henry-authorized",
            profiles=(configured.id,), enabled=True,
        )
        route = CodexModelRoute(
            id="openai-codex/gpt-5.6-luna", provider="openai-codex",
            upstream_model="gpt-5.6-luna", account_pool="henry-codex",
            failure_domain="openai-codex-service",
        )
        runtime = CodexRuntime(
            provider(profiles=(configured,), pools=(account_pool,), models=(route,)),
            profiles={configured.id: object()},
            route_adapters={route.id: object()},
            enabled=True,
        )
        record = runtime.catalog_records[0]
        self.assertTrue(record["configured"])
        self.assertFalse(record["routeable"])
        self.assertFalse(record["healthy"])
        self.assertFalse(record["loaded"])
        self.assertEqual(record["state"], "unavailable")
        self.assertEqual(record["error"], "codex_no_eligible_profile")

    def test_catalog_reports_disabled_pool_and_missing_profile_as_unavailable(self):
        configured = profile(containment_verified=True)
        route = CodexModelRoute(
            id="openai-codex/gpt-5.6-luna", provider="openai-codex",
            upstream_model="gpt-5.6-luna", account_pool="henry-codex",
            failure_domain="openai-codex-service",
        )
        for pool, expected_error in (
            (
                CodexAccountPool(
                    id="henry-codex", authorization_group="henry-authorized",
                    profiles=(configured.id,), enabled=False,
                ),
                "codex_account_pool_disabled",
            ),
            (
                CodexAccountPool(
                    id="henry-codex", authorization_group="henry-authorized",
                    profiles=("missing-profile",), enabled=True,
                ),
                "codex_no_eligible_profile",
            ),
        ):
            runtime = CodexRuntime(
                provider(profiles=(configured,), pools=(pool,), models=(route,)),
                profiles={configured.id: object()},
                route_adapters={route.id: object()},
                enabled=True,
            )
            record = runtime.catalog_records[0]
            self.assertTrue(record["configured"])
            self.assertFalse(record["routeable"])
            self.assertFalse(record["healthy"])
            self.assertFalse(record["loaded"])
            self.assertEqual(record["state"], "unavailable")
            self.assertEqual(record["error"], expected_error)

    def test_unix_transport_is_rejected_before_any_resource_is_constructed(self):
        configured = profile(kind="unix")

        with self.assertRaises(UnsupportedCodexTransport):
            create_codex_runtime(
                provider(profiles=(configured,)),
                transport_factory=RecordingTransport,
                adapter_factory=RecordingAdapter,
                pool_factory=RecordingPool,
            )

        self.assertEqual(RecordingTransport.instances, [])
        self.assertEqual(RecordingAdapter.instances, [])
        self.assertEqual(RecordingPool.instances, [])

    def test_drain_and_close_are_idempotent_and_owned_transport_is_closed(self):
        runtime = create_codex_runtime(
            provider(),
            transport_factory=RecordingTransport,
            adapter_factory=RecordingAdapter,
            pool_factory=RecordingPool,
        )
        transport = runtime.transports["luna-a"]

        self.assertEqual(
            runtime.drain_notifications(),
            {"luna-a": ({"type": "profile.ready"},)},
        )
        self.assertEqual(runtime.drain_notifications(), {})
        self.assertEqual(transport.drain_calls, 1)
        self.assertEqual(runtime.close(), {})
        self.assertEqual(runtime.close(), {})
        self.assertEqual(transport.close_calls, 1)

    def test_partial_construction_closes_owned_transport_when_adapter_fails(self):
        def failing_adapter(*_args, **_kwargs):
            raise RuntimeError("adapter construction failed")

        with self.assertRaises(RuntimeError):
            create_codex_runtime(
                provider(),
                transport_factory=RecordingTransport,
                adapter_factory=failing_adapter,
                pool_factory=RecordingPool,
            )

        self.assertEqual(len(RecordingTransport.instances), 1)
        self.assertEqual(RecordingTransport.instances[0].close_calls, 1)


if __name__ == "__main__":
    unittest.main()
