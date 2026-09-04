from __future__ import annotations

from pathlib import Path
import unittest

from lmo.codex_runtime import (
    CodexRuntime,
    UnsupportedCodexTransport,
    create_codex_runtime,
)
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
        configured = profile()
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

    def test_model_route_exposes_pool_backed_canonical_adapter(self):
        configured = profile()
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
