"""Unit tests for lmo.credential_pool (config, resolvers, rotation)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile
import unittest

from lmo.config import EndpointConfig, load_config
from lmo.credential_pool import (
    AccountStatus,
    CommandResolver,
    CredentialError,
    CredentialOutcome,
    CredentialPool,
    CredentialPoolConfig,
    CredentialPoolRegistry,
    CredentialSourceConfig,
    OAuth2RefreshResolver,
    classify_http_failure,
    parse_credential_pools,
)


def _env_pool(*accounts: tuple[str, int], selection: str = "priority", **overrides) -> CredentialPoolConfig:
    raw = {
        "selection": selection,
        "accounts": {
            account_id: {"priority": priority, "source": {"kind": "env", "env": f"POOL_TOKEN_{account_id.upper()}"}}
            for account_id, priority in accounts
        },
        **overrides,
    }
    return CredentialPoolConfig.parse("test-pool", raw)


class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class ParseConfigCase(unittest.TestCase):
    def test_parses_all_source_kinds(self):
        pools = parse_credential_pools(
            {
                "grok": {
                    "accounts": {
                        "a": {"source": {"kind": "env", "env": "A"}},
                        "b": {"priority": 50, "source": {"kind": "command", "command": "echo x", "json_key": "K"}},
                        "c": {
                            "source": {
                                "kind": "oauth2_refresh_token",
                                "store": "~/.citadel/secrets/pools/grok/c.json",
                                "token_endpoint": "https://auth.example/oauth2/token",
                                "device_authorization_endpoint": "https://auth.example/oauth2/device/code",
                                "client_id": "cid",
                                "scope": "openid offline_access",
                            }
                        },
                    }
                }
            }
        )
        self.assertEqual(set(pools), {"grok"})
        pool = pools["grok"]
        self.assertEqual([a.account_id for a in pool.accounts], ["a", "b", "c"])
        self.assertEqual(pool.accounts[1].priority, 50)
        self.assertEqual(pool.accounts[2].source.store_path, Path("~/.citadel/secrets/pools/grok/c.json").expanduser())
        self.assertEqual(pool.attempt_limit, 3)

    def test_rejects_unknown_keys_and_bad_kinds(self):
        with self.assertRaises(ValueError):
            parse_credential_pools({"p": {"accounts": {"a": {"source": {"kind": "env", "env": "A"}}}, "bogus": 1}})
        with self.assertRaises(ValueError):
            parse_credential_pools({"p": {"accounts": {"a": {"source": {"kind": "magic"}}}}})
        with self.assertRaises(ValueError):
            parse_credential_pools({"p": {"accounts": {}}})
        with self.assertRaises(ValueError):
            parse_credential_pools({"Bad Id": {"accounts": {"a": {"source": {"kind": "env", "env": "A"}}}}})
        with self.assertRaises(ValueError):
            parse_credential_pools({"p": {"accounts": {"a": {"source": {"kind": "oauth2_refresh_token", "store": "x", "token_endpoint": "ftp://nope", "client_id": "c"}}}}})

    def test_max_attempts_is_bounded_by_enabled_accounts(self):
        cfg = _env_pool(("a", 1), ("b", 2), ("c", 3), max_attempts=10)
        self.assertEqual(cfg.attempt_limit, 3)
        cfg = CredentialPoolConfig.parse(
            "p",
            {"accounts": {"a": {"source": {"kind": "env", "env": "A"}}, "b": {"enabled": False, "source": {"kind": "env", "env": "B"}}}},
        )
        self.assertEqual(cfg.attempt_limit, 1)

    def test_endpoint_validation(self):
        with self.assertRaises(ValueError):
            EndpointConfig(name="e", base_url="https://x", auth_header=True, credential_pool="p", api_key_env="K")
        with self.assertRaises(ValueError):
            EndpointConfig(name="e", base_url="https://x", auth_header=False, credential_pool="p")
        EndpointConfig(name="e", base_url="https://x", auth_header=True, credential_pool="p")

    def test_load_config_rejects_unknown_pool_reference(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "endpoints": [
                            {"name": "e", "base_url": "https://x/v1", "auth_header": True, "credential_pool": "missing", "static_only": True, "static_models": ["m"]}
                        ]
                    }
                )
            )
            with self.assertRaises(ValueError):
                load_config(cfg_path)
            cfg_path.write_text(
                json.dumps(
                    {
                        "credential_pools": {"present": {"accounts": {"a": {"source": {"kind": "env", "env": "A"}}}}},
                        "endpoints": [
                            {"name": "e", "base_url": "https://x/v1", "auth_header": True, "credential_pool": "present", "static_only": True, "static_models": ["m"]}
                        ],
                    }
                )
            )
            cfg = load_config(cfg_path)
            self.assertIn("present", cfg.credential_pools)
            self.assertEqual(cfg.endpoints[0].credential_pool, "present")


class ClassifyCase(unittest.TestCase):
    def test_classification(self):
        self.assertIs(classify_http_failure(402, b'"Grok Build usage balance exhausted"'), CredentialOutcome.QUOTA_EXHAUSTED)
        self.assertIs(classify_http_failure(429, b'{"error":{"code":"insufficient_quota"}}'), CredentialOutcome.QUOTA_EXHAUSTED)
        self.assertIs(classify_http_failure(429, b'{"error":"slow down"}'), CredentialOutcome.RATE_LIMITED)
        self.assertIs(classify_http_failure(401, None), CredentialOutcome.AUTH_ERROR)
        self.assertIs(classify_http_failure(403, None), CredentialOutcome.AUTH_ERROR)
        self.assertIs(classify_http_failure(500, None), CredentialOutcome.OTHER)
        self.assertIs(classify_http_failure(400, b"bad request"), CredentialOutcome.OTHER)
        self.assertTrue(CredentialOutcome.QUOTA_EXHAUSTED.rotates)
        self.assertFalse(CredentialOutcome.OTHER.rotates)


class RotationCase(unittest.TestCase):
    def setUp(self):
        for key in ("POOL_TOKEN_A", "POOL_TOKEN_B", "POOL_TOKEN_C"):
            os.environ[key] = key.lower()

    def tearDown(self):
        for key in ("POOL_TOKEN_A", "POOL_TOKEN_B", "POOL_TOKEN_C"):
            os.environ.pop(key, None)

    def test_priority_selection_and_cooldown(self):
        clock = FakeClock()
        pool = CredentialPool(_env_pool(("a", 100), ("b", 200), ("c", 300), rate_limit_cooldown_seconds=60), clock=clock)
        first = pool.select()
        self.assertEqual(first.account_id, "a")
        self.assertEqual(pool.credential(first), "pool_token_a")
        pool.report(first, CredentialOutcome.RATE_LIMITED, error="http_429")
        self.assertIs(pool.get("a").status, AccountStatus.RATE_LIMITED)
        second = pool.select()
        self.assertEqual(second.account_id, "b")
        pool.report(second, CredentialOutcome.SUCCESS)
        # Excluding already-tried accounts within one request skips them.
        self.assertEqual(pool.select(exclude=["b"]).account_id, "c")
        # Cooldown expiry restores the highest-priority account.
        clock.now += 61
        self.assertEqual(pool.select().account_id, "a")
        self.assertIs(pool.get("a").status, AccountStatus.HEALTHY)

    def test_quota_exhaustion_uses_longer_cooldown_and_retry_after(self):
        clock = FakeClock()
        pool = CredentialPool(_env_pool(("a", 1), ("b", 2), quota_cooldown_seconds=3600), clock=clock)
        a = pool.select()
        pool.report(a, CredentialOutcome.QUOTA_EXHAUSTED, retry_after_seconds=30)
        self.assertEqual(pool.get("a").cooldown_until, clock.now + 3600)
        b = pool.select()
        pool.report(b, CredentialOutcome.RATE_LIMITED, retry_after_seconds=7)
        self.assertEqual(pool.get("b").cooldown_until, clock.now + 7)
        self.assertTrue(pool.all_exhausted())
        self.assertEqual(pool.earliest_recovery(), clock.now + 7)
        self.assertIsNone(pool.select())

    def test_other_outcome_keeps_account_healthy(self):
        pool = CredentialPool(_env_pool(("a", 1)))
        a = pool.select()
        self.assertEqual(a.active, 1)
        pool.report(a, CredentialOutcome.OTHER)
        self.assertEqual(a.active, 0)
        self.assertEqual(a.failures, 0)
        self.assertIs(a.status, AccountStatus.HEALTHY)

    def test_round_robin_rotates_start(self):
        pool = CredentialPool(_env_pool(("a", 1), ("b", 1), ("c", 1), selection="round_robin"))
        order = []
        for _ in range(4):
            account = pool.select()
            order.append(account.account_id)
            pool.report(account, CredentialOutcome.SUCCESS)
        self.assertEqual(order, ["a", "b", "c", "a"])

    def test_auth_error_invalidates_resolver(self):
        calls = {"n": 0}

        class Counting(CommandResolver):
            def invalidate(self) -> None:
                calls["n"] += 1
                super().invalidate()

        cfg = CredentialPoolConfig.parse("p", {"accounts": {"a": {"source": {"kind": "command", "command": "echo tok"}}}})
        pool = CredentialPool(cfg, resolver_factory=Counting)
        a = pool.select()
        self.assertEqual(pool.credential(a), "tok")
        pool.report(a, CredentialOutcome.AUTH_ERROR)
        self.assertEqual(calls["n"], 1)
        self.assertIs(a.status, AccountStatus.AUTH_ERROR)

    def test_registry_skips_disabled_pools_and_snapshot_has_no_secrets(self):
        registry = CredentialPoolRegistry(
            {
                "on": _env_pool(("a", 1)),
                "off": CredentialPoolConfig.parse("off", {"enabled": False, "accounts": {"a": {"source": {"kind": "env", "env": "POOL_TOKEN_A"}}}}),
            }
        )
        self.assertIn("on", registry)
        self.assertNotIn("off", registry)
        self.assertEqual(len(registry), 1)
        snapshot = json.dumps(registry.snapshot())
        self.assertNotIn("pool_token_a", snapshot)
        self.assertIn('"account_id": "a"', snapshot)


class CommandResolverCase(unittest.TestCase):
    def test_json_key_lookup_and_cache(self):
        source = CredentialSourceConfig(kind="command", command="echo '{\"values\": {\"KEY\": \"secret\"}}'", json_key="KEY")
        resolver = CommandResolver(source)
        self.assertEqual(resolver.token(), "secret")
        self.assertEqual(resolver.token(), "secret")

    def test_failures_raise_credential_error(self):
        with self.assertRaises(CredentialError):
            CommandResolver(CredentialSourceConfig(kind="command", command="exit 3")).token()
        with self.assertRaises(CredentialError):
            CommandResolver(CredentialSourceConfig(kind="command", command="echo")).token()


class OAuth2ResolverCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Path(self.tmp.name) / "pools" / "p" / "a.json"
        self.source = CredentialSourceConfig(
            kind="oauth2_refresh_token",
            store_path=self.store,
            token_endpoint="https://auth.example/oauth2/token",
            device_authorization_endpoint="https://auth.example/oauth2/device/code",
            client_id="cid",
            scope="openid offline_access",
            refresh_skew_seconds=10,
        )
        self.posts: list[tuple[str, dict[str, str]]] = []

    def tearDown(self):
        self.tmp.cleanup()

    def _resolver(self, responses):
        queue = list(responses)

        def post_form(url, form, **_):
            self.posts.append((url, dict(form)))
            return queue.pop(0)

        return OAuth2RefreshResolver(self.source, post_form=post_form)

    def test_missing_store_is_a_credential_error(self):
        with self.assertRaises(CredentialError) as ctx:
            self._resolver([]).token()
        self.assertIn("pool login", str(ctx.exception))

    def test_fresh_token_is_returned_without_refresh(self):
        resolver = self._resolver([])
        resolver.write({"access_token": "fresh", "refresh_token": "r1", "expires_at": 4_000_000_000})
        self.assertEqual(resolver.token(), "fresh")
        self.assertEqual(self.posts, [])
        mode = stat.S_IMODE(self.store.stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_expired_token_refreshes_and_rotates_refresh_token(self):
        resolver = self._resolver([(200, {"access_token": "new", "refresh_token": "r2", "expires_in": 3600})])
        resolver.write({"access_token": "old", "refresh_token": "r1", "expires_at": 1})
        self.assertEqual(resolver.token(), "new")
        url, form = self.posts[0]
        self.assertEqual(url, "https://auth.example/oauth2/token")
        self.assertEqual(form["grant_type"], "refresh_token")
        self.assertEqual(form["refresh_token"], "r1")
        self.assertEqual(form["client_id"], "cid")
        on_disk = json.loads(self.store.read_text())
        self.assertEqual(on_disk["access_token"], "new")
        self.assertEqual(on_disk["refresh_token"], "r2")
        self.assertGreater(on_disk["expires_at"], 1)
        # Second call is served from the refreshed cache.
        self.assertEqual(resolver.token(), "new")
        self.assertEqual(len(self.posts), 1)

    def test_invalidate_forces_refresh(self):
        resolver = self._resolver([(200, {"access_token": "again", "expires_in": 60})])
        resolver.write({"access_token": "fresh", "refresh_token": "r1", "expires_at": 4_000_000_000})
        resolver.invalidate()
        self.assertEqual(resolver.token(), "again")
        # Refresh token is kept when the provider does not rotate it.
        self.assertEqual(json.loads(self.store.read_text())["refresh_token"], "r1")

    def test_refresh_failure_is_credential_error(self):
        resolver = self._resolver([(400, {"error": "invalid_grant"})])
        resolver.write({"access_token": "old", "refresh_token": "r1", "expires_at": 1})
        with self.assertRaises(CredentialError) as ctx:
            resolver.token()
        self.assertIn("invalid_grant", str(ctx.exception))

    def test_device_login_polls_until_authorized(self):
        resolver = self._resolver(
            [
                (200, {"device_code": "dc", "user_code": "ABCD-EFGH", "verification_uri": "https://auth.example/activate", "interval": 1, "expires_in": 600}),
                (400, {"error": "authorization_pending"}),
                (400, {"error": "slow_down"}),
                (200, {"access_token": "granted", "refresh_token": "rg", "expires_in": 7200, "token_type": "Bearer"}),
            ]
        )
        prompts = []
        sleeps = []
        resolver.device_login(prompt=lambda url, code, interval: prompts.append((url, code, interval)), sleep=sleeps.append)
        self.assertEqual(prompts, [("https://auth.example/activate", "ABCD-EFGH", 1.0)])
        self.assertEqual(sleeps, [1.0, 1.0, 6.0])
        device_url, device_form = self.posts[0]
        self.assertEqual(device_url, "https://auth.example/oauth2/device/code")
        self.assertEqual(device_form, {"client_id": "cid", "scope": "openid offline_access"})
        self.assertEqual(self.posts[1][1]["grant_type"], "urn:ietf:params:oauth:grant-type:device_code")
        self.assertEqual(self.posts[1][1]["device_code"], "dc")
        on_disk = json.loads(self.store.read_text())
        self.assertEqual(on_disk["access_token"], "granted")
        self.assertEqual(on_disk["refresh_token"], "rg")
        self.assertEqual(resolver.token(), "granted")

    def test_device_login_denied(self):
        resolver = self._resolver(
            [
                (200, {"device_code": "dc", "user_code": "X", "verification_uri": "https://auth.example/activate", "interval": 1}),
                (400, {"error": "access_denied"}),
            ]
        )
        with self.assertRaises(CredentialError) as ctx:
            resolver.device_login(prompt=lambda *_: None, sleep=lambda _: None)
        self.assertIn("access_denied", str(ctx.exception))
        self.assertFalse(self.store.exists())


if __name__ == "__main__":
    unittest.main()
