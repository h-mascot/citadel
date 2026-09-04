from collections.abc import Mapping
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from lmo.catalog import discover_catalog
from lmo.config import EndpointConfig, Policy, load_config


class FailoverConfigTests(unittest.TestCase):
    def _load(self, aliases, endpoints=None, provider=None, extra=None):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            data = {
                "model_aliases": aliases,
                "endpoints": endpoints if endpoints is not None else [
                    {
                        "name": "primary",
                        "base_url": "https://primary.example/v1",
                        "kind": "openai",
                        "static_models": ["model"],
                        "failure_domain": "primary",
                    },
                    {
                        "name": "fallback",
                        "base_url": "https://fallback.example/v1",
                        "kind": "openai-responses",
                        "static_models": ["model"],
                        "failure_domain": "fallback",
                    },
                    {
                        "name": "azure-openai-responses",
                        "base_url": "https://azure.example/v1",
                        "kind": "azure-openai-responses",
                        "static_models": ["gpt-5.6-terra"],
                        "failure_domain": "azure",
                    },
                ],
            }
            if provider is not None:
                data["providers"] = {"openai-codex": provider}
            if extra is not None:
                data.update(extra)
            path.write_text(json.dumps(data))
            return load_config(path)

    def _codex_provider(self):
        return {
            "kind": "codex_app_server",
            "profiles": {
                "account-a": {
                    "authorization_group": "group-a",
                    "auth_home": "/tmp/citadel-codex/auth/account-a",
                    "transport": {
                        "kind": "stdio",
                        "argv": ["/usr/local/bin/codex", "app-server"],
                        "cwd": "/tmp/citadel-codex/runtime",
                    },
                },
            },
            "account_pools": {
                "default": {
                    "authorization_group": "group-a",
                    "profiles": ["account-a"],
                    "affinity_ttl_seconds": 86400,
                    "rebind_on_preoutput_quota": True,
                },
            },
        }

    def _load_codex(self, provider=None):
        return self._load({}, provider=provider or self._codex_provider())

    def test_production_activation_and_authorization_groups_are_strict(self):
        config = self._load({})
        self.assertFalse(config.http_failover_active_enabled)
        self.assertEqual(config.codex_authorization_groups, ())

        config = self._load(
            {},
            extra={
                "http_failover_active_enabled": True,
                "codex_authorization_groups": ["henry-authorized"],
            },
        )
        self.assertTrue(config.http_failover_active_enabled)
        self.assertEqual(config.codex_authorization_groups, ("henry-authorized",))

        with self.assertRaisesRegex(ValueError, "http_failover_active_enabled must be a boolean"):
            self._load({}, extra={"http_failover_active_enabled": "true"})
        with self.assertRaisesRegex(ValueError, "codex_authorization_groups must be a list"):
            self._load({}, extra={"codex_authorization_groups": "henry-authorized"})
        with self.assertRaisesRegex(ValueError, "codex_authorization_groups must not contain duplicates"):
            self._load(
                {},
                extra={"codex_authorization_groups": ["henry-authorized", "henry-authorized"]},
            )

    def test_literal_canonical_section_5_6_yaml_equivalent_dictionary_parses(self):
        provider = {
            "kind": "codex_app_server",
            "profiles": {
                "authorized-profile-a": {
                    "enabled": False,
                    "authorization_group": "henry-authorized",
                    "priority": 100,
                    "max_concurrent_turns": 1,
                    "auth_home": "/absolute/non-repository/path/profile-a",
                    "transport": {
                        "kind": "stdio",
                        "argv": ["/absolute/path/to/codex", "app-server"],
                        "cwd": "/absolute/non-repository/path",
                    },
                },
                "authorized-profile-b": {
                    "enabled": False,
                    "authorization_group": "henry-authorized",
                    "priority": 100,
                    "max_concurrent_turns": 1,
                    "auth_home": "/absolute/non-repository/path/profile-b",
                    "transport": {
                        "kind": "unix",
                        "socket_path": "/absolute/local/path/profile-b.sock",
                    },
                },
            },
            "account_pools": {
                "henry-codex": {
                    "authorization_group": "henry-authorized",
                    "profiles": ["authorized-profile-a", "authorized-profile-b"],
                    "affinity_ttl_seconds": 86400,
                    "rebind_on_preoutput_quota": True,
                },
            },
        }

        config = self._load_codex(provider)
        codex = config.openai_codex
        self.assertIsInstance(codex.profiles, Mapping)
        self.assertIsInstance(codex.account_pools, Mapping)
        profile = codex.profiles["authorized-profile-a"]
        pool = codex.account_pools["henry-codex"]
        self.assertEqual(profile.id, "authorized-profile-a")
        self.assertEqual(profile.priority, 100)
        self.assertEqual(profile.max_concurrent_turns, 1)
        self.assertEqual(profile.transport.kind, "stdio")
        self.assertFalse(pool.enabled)
        self.assertEqual(pool.profiles, ("authorized-profile-a", "authorized-profile-b"))

    def test_rejects_obsolete_codex_list_name_and_type_shapes(self):
        provider = deepcopy(self._codex_provider())
        provider["profiles"] = [{
            "name": "account-a",
            "authorization_group": "group-a",
            "auth_home": "/tmp/citadel-codex/auth/account-a",
            "transport": {
                "type": "stdio",
                "argv": ["/usr/local/bin/codex", "app-server"],
                "cwd": "/tmp/citadel-codex/runtime",
            },
        }]
        with self.assertRaisesRegex(ValueError, "profiles"):
            self._load_codex(provider)

        provider = deepcopy(self._codex_provider())
        provider["account_pools"] = [{
            "name": "default",
            "authorization_group": "group-a",
            "profiles": ["account-a"],
        }]
        with self.assertRaisesRegex(ValueError, "account_pools"):
            self._load_codex(provider)

        for location, field in (("profiles", "name"), ("account_pools", "name")):
            with self.subTest(location=location, field=field):
                provider = deepcopy(self._codex_provider())
                entry = provider[location]["account-a" if location == "profiles" else "default"]
                entry[field] = "obsolete-id"
                with self.assertRaisesRegex(ValueError, r"name|unknown"):
                    self._load_codex(provider)

        provider = deepcopy(self._codex_provider())
        provider["profiles"]["account-a"]["transport"] = {
            "type": "stdio",
            "argv": ["/usr/local/bin/codex", "app-server"],
            "cwd": "/tmp/citadel-codex/runtime",
        }
        with self.assertRaisesRegex(ValueError, r"type|unknown"):
            self._load_codex(provider)

    def test_rejects_pool_level_priority_and_concurrency(self):
        for field, value in (("priority", 100), ("max_concurrent_turns", 1)):
            with self.subTest(field=field):
                provider = {
                    "kind": "codex_app_server",
                    "profiles": {
                        "account-a": {
                            "authorization_group": "group-a",
                            "auth_home": "/tmp/citadel-codex/auth/account-a",
                            "transport": {
                                "kind": "stdio",
                                "argv": ["/usr/local/bin/codex", "app-server"],
                                "cwd": "/tmp/citadel-codex/runtime",
                            },
                        },
                    },
                    "account_pools": {
                        "default": {
                            "authorization_group": "group-a",
                            "profiles": ["account-a"],
                            field: value,
                        },
                    },
                }
                with self.assertRaisesRegex(ValueError, field):
                    self._load_codex(provider)

    def _failover_alias(self, failover, target="primary/model"):
        return {
            "citadel/test": {
                "target": target,
                "fail_closed": False,
                "failover": failover,
            },
        }

    def test_alias_without_policy_preserves_legacy_shape(self):
        config = self._load({
            "citadel/string": "legacy/string-target",
            "citadel/object": {
                "target": "legacy/object-target",
                "description": "legacy alias",
            },
        })

        string_alias = config.model_aliases["citadel/string"]
        object_alias = config.model_aliases["citadel/object"]
        self.assertEqual(string_alias.target, "legacy/string-target")
        self.assertEqual(object_alias.target, "legacy/object-target")
        self.assertEqual(object_alias.description, "legacy alias")
        self.assertIsNone(string_alias.failover)
        self.assertIsNone(object_alias.failover)

    def test_observe_policy_parses_normative_defaults(self):
        config = self._load({
            "citadel/observe": {
                "target": "primary/model",
                "fail_closed": False,
                "failover": {
                    "mode": "observe",
                    "candidates": [{
                        "target": "azure-openai-responses/gpt-5.6-terra",
                        "apis": ["chat_completions", "responses"],
                    }],
                },
            },
        })

        alias = config.model_aliases["citadel/observe"]
        policy = alias.failover
        candidate = policy.candidates[0]
        self.assertFalse(alias.fail_closed)
        self.assertEqual(policy.mode, "observe")
        self.assertEqual(policy.max_attempts, 3)
        self.assertEqual(policy.overall_deadline_ms, 60000)
        self.assertEqual(policy.backoff.initial_ms, 100)
        self.assertEqual(policy.backoff.max_ms, 500)
        self.assertEqual(policy.backoff.multiplier, 2.0)
        self.assertEqual(policy.backoff.jitter_fraction, 0.20)
        self.assertEqual(policy.ambiguous_replay, "never")
        self.assertEqual(candidate.target, "azure-openai-responses/gpt-5.6-terra")
        self.assertEqual(candidate.apis, ("chat_completions", "responses"))
        with self.assertRaises(AttributeError):
            candidate.apis.append("completions")

    def test_fail_closed_rejects_nonempty_candidates(self):
        with self.assertRaisesRegex(ValueError, "fail_closed"):
            self._load({
                "citadel/closed": {
                    "target": "primary/model",
                    "fail_closed": True,
                    "failover": {
                        "mode": "active",
                        "candidates": [{
                            "target": "azure-openai-responses/gpt-5.6-terra",
                            "apis": ["responses"],
                        }],
                    },
                },
            })

    def test_rejects_invalid_attempt_deadline_and_backoff_bounds(self):
        cases = [
            ("max_attempts", 0),
            ("max_attempts", 4),
            ("max_attempts", True),
            ("max_attempts", False),
            ("max_attempts", 1.5),
            ("max_attempts", "2"),
            ("overall_deadline_ms", 999),
            ("overall_deadline_ms", 120001),
            ("overall_deadline_ms", True),
            ("overall_deadline_ms", 1000.5),
            ("initial_ms", 49),
            ("initial_ms", 1001),
            ("initial_ms", False),
            ("initial_ms", 50.5),
            ("max_ms", 49),
            ("max_ms", 2001),
            ("max_ms", True),
            ("max_ms", 50.5),
            ("multiplier", 0.99),
            ("multiplier", 3.01),
            ("multiplier", True),
            ("multiplier", "2"),
            ("jitter_fraction", -0.01),
            ("jitter_fraction", 0.51),
            ("jitter_fraction", False),
            ("jitter_fraction", "0.2"),
        ]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                failover = {
                    "mode": "active",
                    "candidates": [],
                    "backoff": {},
                }
                if field in {"initial_ms", "max_ms", "multiplier", "jitter_fraction"}:
                    failover["backoff"] = {field: value}
                else:
                    failover[field] = value
                with self.assertRaisesRegex(ValueError, field):
                    self._load(self._failover_alias(failover))

        with self.subTest(field="max_ms", constraint="at least initial_ms"):
            with self.assertRaisesRegex(ValueError, "max_ms"):
                self._load(self._failover_alias({
                    "mode": "active",
                    "candidates": [],
                    "backoff": {"initial_ms": 1000, "max_ms": 999},
                }))

    def test_rejects_invalid_ambiguous_replay(self):
        for value in ("never", "require_idempotency_key"):
            with self.subTest(value=value):
                config = self._load(self._failover_alias({
                    "mode": "active",
                    "ambiguous_replay": value,
                }))
                self.assertEqual(config.model_aliases["citadel/test"].failover.ambiguous_replay, value)

        for value in ("always", "require_key", "", None, True, 0):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "ambiguous_replay"):
                    self._load(self._failover_alias({
                        "mode": "active",
                        "ambiguous_replay": value,
                    }))

    def test_rejects_invalid_candidate_apis(self):
        for value in (["chat_completions"], ["responses"], ["chat_completions", "responses"]):
            with self.subTest(value=value):
                config = self._load(self._failover_alias({
                    "mode": "active",
                    "candidates": [{"target": "fallback/model", "apis": value}],
                }))
                self.assertEqual(config.model_aliases["citadel/test"].failover.candidates[0].apis, tuple(value))

        for value in ("responses", [], ["responses", "responses"], ["responses", "unknown"], [1]):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "apis"):
                    self._load(self._failover_alias({
                        "mode": "active",
                        "candidates": [{"target": "fallback/model", "apis": value}],
                    }))

    def test_rejects_duplicate_candidate(self):
        with self.assertRaisesRegex(ValueError, "candidates"):
            self._load(self._failover_alias({
                "mode": "active",
                "candidates": [
                    {"target": "fallback/model", "apis": ["responses"]},
                    {"target": "fallback/model", "apis": ["chat_completions"]},
                ],
            }))

    def test_rejects_primary_as_candidate(self):
        with self.assertRaisesRegex(ValueError, "candidates"):
            self._load(self._failover_alias({
                "mode": "active",
                "candidates": [{"target": "primary/model", "apis": ["chat_completions"]}],
            }))

    def test_rejects_alias_candidate(self):
        aliases = self._failover_alias({
            "mode": "active",
            "candidates": [{"target": "citadel/fallback", "apis": ["chat_completions"]}],
        })
        aliases["citadel/fallback"] = "fallback/model"

        with self.assertRaisesRegex(ValueError, r"citadel/fallback.*alias"):
            self._load(aliases)

    def test_rejects_missing_failure_domain(self):
        endpoints = [
            {
                "name": "primary",
                "base_url": "https://primary.example/v1",
                "kind": "openai",
                "static_models": ["model"],
            },
            {
                "name": "fallback",
                "base_url": "https://fallback.example/v1",
                "kind": "openai-responses",
                "static_models": ["model"],
                "failure_domain": "fallback",
            },
        ]
        with self.assertRaisesRegex(ValueError, r"primary.*failure_domain"):
            self._load(self._failover_alias({
                "mode": "active",
                "candidates": [{"target": "fallback/model", "apis": ["responses"]}],
            }), endpoints)

    def test_rejects_invalid_failure_domain(self):
        valid_fallback = {
            "name": "fallback",
            "base_url": "https://fallback.example/v1",
            "kind": "openai-responses",
            "static_models": ["model"],
            "failure_domain": "fallback",
        }
        for value in ("", "Upper", "has space", "has/slash", "a" * 65):
            with self.subTest(value=value):
                endpoints = [{
                    "name": "primary",
                    "base_url": "https://primary.example/v1",
                    "kind": "openai",
                    "static_models": ["model"],
                    "failure_domain": value,
                }, valid_fallback]
                with self.assertRaisesRegex(ValueError, r"failure_domain"):
                    self._load(self._failover_alias({
                        "mode": "active",
                        "candidates": [{"target": "fallback/model", "apis": ["responses"]}],
                    }), endpoints)

        config = self._load(self._failover_alias({
            "mode": "active",
            "candidates": [{"target": "fallback/model", "apis": ["responses"]}],
        }), [
            {
                "name": "primary",
                "base_url": "https://primary.example/v1",
                "kind": "openai",
                "static_models": ["model"],
                "failure_domain": "a0.zone-name_1",
            },
            valid_fallback,
        ])
        self.assertEqual(config.endpoints[0].failure_domain, "a0.zone-name_1")

    def test_rejects_responses_candidate_without_responses_support(self):
        aliases = self._failover_alias({
            "mode": "active",
            "candidates": [{"target": "fallback/model", "apis": ["responses"]}],
        })
        for kind in ("openai", "openai-responses", "azure-openai-responses"):
            with self.subTest(kind=kind):
                endpoints = [
                    {
                        "name": "primary",
                        "base_url": "https://primary.example/v1",
                        "kind": "openai",
                        "static_models": ["model"],
                        "failure_domain": "primary",
                    },
                    {
                        "name": "fallback",
                        "base_url": "https://fallback.example/v1",
                        "kind": kind,
                        "static_models": ["model"],
                        "failure_domain": "fallback",
                    },
                ]
                if kind == "openai":
                    with self.assertRaisesRegex(ValueError, r"responses"):
                        self._load(aliases, endpoints)
                else:
                    self._load(aliases, endpoints)

    def test_rejects_unknown_canonical_candidate(self):
        with self.assertRaisesRegex(ValueError, r"fallback/not-declared"):
            self._load(self._failover_alias({
                "mode": "active",
                "candidates": [{
                    "target": "fallback/not-declared",
                    "apis": ["chat_completions"],
                }],
            }))

    def test_catalog_record_carries_failure_domain(self):
        records = discover_catalog([
            EndpointConfig(
                name="configured",
                base_url="https://configured.example/v1",
                static_only=True,
                requires_auth=False,
                static_models=["model"],
                failure_domain="zone-a",
            ),
        ], {"default": Policy()})

        self.assertEqual(records[0].to_dict()["failure_domain"], "zone-a")

    def test_codex_profiles_default_disabled_and_pool_parses(self):
        config = self._load_codex()
        codex = config.openai_codex
        profile = codex.profiles["account-a"]
        pool = codex.account_pools["default"]

        self.assertEqual(codex.kind, "codex_app_server")
        self.assertFalse(codex.enabled)
        self.assertFalse(profile.enabled)
        self.assertEqual(profile.id, "account-a")
        self.assertEqual(profile.transport.kind, "stdio")
        self.assertEqual(profile.transport.argv, ("/usr/local/bin/codex", "app-server"))
        self.assertEqual(profile.priority, 100)
        self.assertEqual(profile.max_concurrent_turns, 1)
        self.assertEqual(pool.affinity_ttl_seconds, 86400)
        self.assertTrue(pool.rebind_on_preoutput_quota)
        self.assertIsInstance(codex.profiles, Mapping)
        self.assertIsInstance(codex.account_pools, Mapping)
        self.assertIsInstance(pool.profiles, tuple)
        with self.assertRaises(TypeError):
            codex.profiles["account-b"] = profile
        with self.assertRaises(TypeError):
            codex.account_pools["other"] = pool
        with self.assertRaises(AttributeError):
            profile.transport.argv.append("--unsafe")
        with self.assertRaises(AttributeError):
            pool.profiles.append("account-b")
        with self.assertRaises((AttributeError, TypeError)):
            profile.enabled = True

    def test_rejects_unknown_or_secret_codex_fields(self):
        locations = {
            "provider": lambda provider: provider,
            "profile": lambda provider: provider["profiles"]["account-a"],
            "transport": lambda provider: provider["profiles"]["account-a"]["transport"],
            "pool": lambda provider: provider["account_pools"]["default"],
        }
        for location, select in locations.items():
            with self.subTest(location=location, field="unexpected"):
                provider = deepcopy(self._codex_provider())
                select(provider)["unexpected"] = True
                with self.assertRaisesRegex(ValueError, r"unexpected|unknown"):
                    self._load_codex(provider)

        for location, select in locations.items():
            for field in ("token", "refresh_token", "cookie", "password", "api_key"):
                with self.subTest(location=location, field=field):
                    provider = deepcopy(self._codex_provider())
                    select(provider)[field] = "secret-shaped-value"
                    with self.assertRaisesRegex(ValueError, field):
                        self._load_codex(provider)

    def test_rejects_websocket_codex_transport(self):
        provider = deepcopy(self._codex_provider())
        provider["profiles"]["account-a"]["transport"] = {
            "kind": "websocket",
            "url": "ws://127.0.0.1:9000",
        }
        with self.assertRaisesRegex(ValueError, "transport"):
            self._load_codex(provider)

        for transport in (
            {
                "kind": "stdio",
                "argv": ["/usr/local/bin/codex", "app-server"],
                "cwd": "/tmp/citadel-codex/runtime",
            },
            {
                "kind": "unix",
                "socket_path": "/tmp/citadel-codex/app-server.sock",
            },
        ):
            with self.subTest(transport=transport["kind"]):
                provider = deepcopy(self._codex_provider())
                provider["profiles"]["account-a"]["transport"] = transport
                config = self._load_codex(provider)
                self.assertEqual(
                    config.openai_codex.profiles["account-a"].transport.kind,
                    transport["kind"],
                )

    def test_rejects_relative_or_shared_codex_auth_home(self):
        config = self._load_codex()
        self.assertEqual(
            config.openai_codex.profiles["account-a"].auth_home,
            Path("/tmp/citadel-codex/auth/account-a"),
        )

        repo_root = Path(__file__).resolve().parents[1]
        for auth_home in ("relative/auth", "~/citadel-codex/auth", str(repo_root / "auth" / "account-a")):
            with self.subTest(auth_home=auth_home):
                provider = deepcopy(self._codex_provider())
                provider["profiles"]["account-a"]["auth_home"] = auth_home
                with self.assertRaisesRegex(ValueError, "auth_home"):
                    self._load_codex(provider)

        provider = deepcopy(self._codex_provider())
        provider["profiles"]["account-b"] = {
            "authorization_group": "group-a",
            "auth_home": provider["profiles"]["account-a"]["auth_home"],
            "transport": {
                "kind": "unix",
                "socket_path": "/tmp/citadel-codex/account-b.sock",
            },
        }
        provider["account_pools"]["default"]["profiles"].append("account-b")
        with self.assertRaisesRegex(ValueError, "auth_home"):
            self._load_codex(provider)

    def test_rejects_external_symlink_resolving_into_worktree_for_auth_and_cwd(self):
        repo_root = Path(__file__).resolve().parents[1]
        with TemporaryDirectory() as directory:
            outside = Path(directory)
            repository_link = outside / "repository-link"
            repository_link.symlink_to(repo_root, target_is_directory=True)

            provider = deepcopy(self._codex_provider())
            provider["profiles"]["account-a"]["auth_home"] = str(
                repository_link / "not-yet-created-auth-home"
            )
            with self.assertRaisesRegex(ValueError, "auth_home"):
                self._load_codex(provider)

            provider = deepcopy(self._codex_provider())
            provider["profiles"]["account-a"]["auth_home"] = str(outside / "account-a")
            provider["profiles"]["account-a"]["transport"]["cwd"] = str(
                repository_link / "not-yet-created-runtime"
            )
            with self.assertRaisesRegex(ValueError, "cwd"):
                self._load_codex(provider)

    def test_rejects_enabled_stdio_executable_inside_worktree_or_symlink(self):
        repo_root = Path(__file__).resolve().parents[1]
        provider = deepcopy(self._codex_provider())
        provider["enabled"] = True
        provider["profiles"]["account-a"]["enabled"] = True
        provider["profiles"]["account-a"]["containment_verified"] = True
        provider["profiles"]["account-a"]["transport"]["argv"] = [
            str(repo_root / "bin" / "codex"),
            "app-server",
        ]
        with self.assertRaisesRegex(ValueError, "argv"):
            self._load_codex(provider)

        with TemporaryDirectory() as directory:
            outside = Path(directory)
            repository_link = outside / "repository-link"
            repository_link.symlink_to(repo_root, target_is_directory=True)
            provider = deepcopy(self._codex_provider())
            provider["enabled"] = True
            provider["profiles"]["account-a"]["enabled"] = True
            provider["profiles"]["account-a"]["containment_verified"] = True
            provider["profiles"]["account-a"]["transport"]["argv"] = [
                str(repository_link / "bin" / "codex"),
                "app-server",
            ]
            with self.assertRaisesRegex(ValueError, "argv"):
                self._load_codex(provider)

    def test_rejects_invalid_codex_transport_paths(self):
        valid_stdio = {
            "kind": "stdio",
            "argv": ["/usr/local/bin/codex", "app-server"],
            "cwd": "/tmp/citadel-codex/runtime",
        }
        invalid_transports = [
            ({**valid_stdio, "argv": []}, "argv"),
            ({**valid_stdio, "argv": ["codex", "app-server"]}, "argv"),
            ({**valid_stdio, "argv": ["~/.local/bin/codex", "app-server"]}, "argv"),
            ({**valid_stdio, "cwd": "relative/runtime"}, "cwd"),
            ({**valid_stdio, "cwd": str(Path(__file__).resolve().parents[1] / "runtime")}, "cwd"),
            ({"kind": "unix", "socket_path": "relative/app-server.sock"}, "socket_path"),
            ({"kind": "unix", "socket_path": "~/app-server.sock"}, "socket_path"),
            ({**valid_stdio, "shell": False}, "shell"),
            ({**valid_stdio, "env": {}}, "env"),
        ]
        for transport, field in invalid_transports:
            with self.subTest(field=field, transport=transport):
                provider = deepcopy(self._codex_provider())
                provider["profiles"]["account-a"]["transport"] = transport
                with self.assertRaisesRegex(ValueError, field):
                    self._load_codex(provider)

    def test_rejects_inline_codex_credentials(self):
        invalid_argv = [
            ["/usr/local/bin/codex", "https://alice:secret@example.com"],
            ["/usr/local/bin/codex", "Bearer secret-token"],
            ["/usr/local/bin/codex", "token=secret-token"],
            ["/usr/local/bin/codex", "--token", "secret-token"],
            ["/usr/local/bin/codex", "--api-key=secret-token"],
            ["/usr/local/bin/codex", "--access-token", "secret-token"],
        ]
        for argv in invalid_argv:
            with self.subTest(argv=argv):
                provider = deepcopy(self._codex_provider())
                provider["profiles"]["account-a"]["transport"]["argv"] = argv
                with self.assertRaisesRegex(ValueError, r"credential|token|bearer|userinfo"):
                    self._load_codex(provider)

    def test_rejects_codex_authorization_group_mismatch(self):
        self._load_codex()
        cases = []

        provider = deepcopy(self._codex_provider())
        provider["profiles"]["account-a"]["authorization_group"] = ""
        cases.append((provider, "authorization_group"))

        provider = deepcopy(self._codex_provider())
        provider["account_pools"]["default"]["authorization_group"] = ""
        cases.append((provider, "authorization_group"))

        provider = deepcopy(self._codex_provider())
        provider["account_pools"]["default"]["authorization_group"] = "group-b"
        cases.append((provider, "authorization_group"))

        provider = deepcopy(self._codex_provider())
        provider["account_pools"]["default"]["profiles"] = ["missing-profile"]
        cases.append((provider, "profile"))

        provider = deepcopy(self._codex_provider())
        provider["profiles"]["account-b"] = {
            "authorization_group": "group-b",
            "auth_home": "/tmp/citadel-codex/auth/account-b",
            "transport": {
                "kind": "unix",
                "socket_path": "/tmp/citadel-codex/account-b.sock",
            },
        }
        provider["account_pools"]["default"]["profiles"].append("account-b")
        cases.append((provider, "authorization_group"))

        provider = deepcopy(self._codex_provider())
        provider["account_pools"]["other"] = {
            "authorization_group": "group-b",
            "profiles": ["account-a"],
            "affinity_ttl_seconds": 86400,
            "rebind_on_preoutput_quota": True,
        }
        cases.append((provider, "authorization_group"))

        for provider, field in cases:
            with self.subTest(field=field, provider=provider):
                with self.assertRaisesRegex(ValueError, field):
                    self._load_codex(provider)

    def test_rejects_invalid_codex_profile_and_pool_bounds(self):
        invalid_bounds = {
            "priority": (-1, 1001, True),
            "max_concurrent_turns": (0, 17, False),
            "affinity_ttl_seconds": (299, 604801, True),
        }
        for field, values in invalid_bounds.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    provider = deepcopy(self._codex_provider())
                    location = "profiles" if field in {"priority", "max_concurrent_turns"} else "account_pools"
                    entry_id = "account-a" if location == "profiles" else "default"
                    provider[location][entry_id][field] = value
                    with self.assertRaisesRegex(ValueError, field):
                        self._load_codex(provider)

        for field, value in (("enabled", 1), ("enabled", "false")):
            with self.subTest(location="provider", field=field, value=value):
                provider = deepcopy(self._codex_provider())
                provider[field] = value
                with self.assertRaisesRegex(ValueError, field):
                    self._load_codex(provider)
            with self.subTest(location="profile", field=field, value=value):
                provider = deepcopy(self._codex_provider())
                provider["profiles"]["account-a"][field] = value
                with self.assertRaisesRegex(ValueError, field):
                    self._load_codex(provider)

        for field, value in (("rebind_on_preoutput_quota", 1), ("rebind_on_preoutput_quota", "true")):
            with self.subTest(field=field, value=value):
                provider = deepcopy(self._codex_provider())
                provider["account_pools"]["default"][field] = value
                with self.assertRaisesRegex(ValueError, field):
                    self._load_codex(provider)


if __name__ == "__main__":
    unittest.main()
