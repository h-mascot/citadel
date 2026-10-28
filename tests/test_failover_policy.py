from __future__ import annotations

import unittest
from dataclasses import FrozenInstanceError

from lmo.failover_policy import (
    CrossProviderPolicy,
    PrincipalContext,
    RequestDataClassification,
    TransitionRule,
    authorize_pool_use,
    evaluate_transition,
    hash_principal_identifier,
)


class _NoPrincipalResolver:
    def resolve(self, request=None):
        return None


class _TrustedResolver:
    def __init__(self, principal):
        self.principal = principal

    def resolve(self, request=None):
        return self.principal


class FailoverPolicyTests(unittest.TestCase):
    def setUp(self):
        self.principal = PrincipalContext(
            "principal-secret-123",
            {"henry-authorized", "internal"},
        )

    def test_principal_and_classification_are_immutable_snapshots(self):
        groups = {"henry-authorized"}
        principal = PrincipalContext("stable-id", groups)
        groups.add("spoofed")
        self.assertEqual(principal.authorization_groups, frozenset({"henry-authorized"}))
        with self.assertRaises(FrozenInstanceError):
            principal.stable_id = "other"
        classification = RequestDataClassification("Confidential")
        self.assertEqual(classification.data_class, "confidential")
        with self.assertRaises(FrozenInstanceError):
            classification.data_class = "public"

    def test_spoofed_citadel_caller_header_cannot_authorize(self):
        decision = authorize_pool_use(
            resolver=_NoPrincipalResolver(),
            request={"headers": {"X-Citadel-Caller": "henry-authorized"}},
            client_headers={"X-Citadel-Caller": "henry-authorized"},
            authorization_group="henry-authorized",
        )
        self.assertFalse(decision)
        self.assertEqual(decision.reason, "missing_trusted_principal")

    def test_missing_resolver_or_groups_denies_pool_use(self):
        self.assertFalse(authorize_pool_use(authorization_group="henry-authorized"))
        self.assertFalse(authorize_pool_use(self.principal))
        self.assertEqual(
            authorize_pool_use(
                resolver=_TrustedResolver(self.principal),
                authorization_group="missing-group",
            ).reason,
            "authorization_group_denied",
        )
        self.assertTrue(
            authorize_pool_use(
                resolver=_TrustedResolver(self.principal),
                authorization_group="HENRY-AUTHORIZED",
            )
        )

    def test_same_provider_and_failure_domain_requires_authorization(self):
        allowed = evaluate_transition(
            "citadel/luna",
            RequestDataClassification("internal"),
            "azure",
            "shared-a",
            "azure",
            "shared-a",
            principal=self.principal,
            authorization_group="henry-authorized",
        )
        self.assertTrue(allowed)
        self.assertEqual(allowed.reason, "same_provider_and_failure_domain")
        denied = evaluate_transition(
            "citadel/luna",
            "internal",
            "azure",
            "shared-a",
            "azure",
            "shared-a",
        )
        self.assertFalse(denied)
        self.assertEqual(denied.reason, "missing_trusted_principal")

    def test_cross_provider_defaults_to_deny(self):
        decision = evaluate_transition(
            "citadel/luna",
            "internal",
            "azure",
            "azure-primary",
            "openai",
            "openai-primary",
            principal=self.principal,
            authorization_group="henry-authorized",
        )
        self.assertFalse(decision)
        self.assertEqual(
            decision.reason,
            "provider_or_failure_domain_transition_denied",
        )

    def test_cross_failure_domain_defaults_to_deny(self):
        decision = evaluate_transition(
            "citadel/luna",
            "internal",
            "azure",
            "azure-primary",
            "azure",
            "azure-secondary",
            principal=self.principal,
            authorization_group="henry-authorized",
        )
        self.assertFalse(decision)

    def test_explicit_allowlisted_cross_provider_transition_is_allowed(self):
        rule = TransitionRule(
            "citadel/luna",
            "internal",
            "azure",
            "azure-primary",
            "openai",
            "openai-primary",
        )
        policy = CrossProviderPolicy([rule])
        decision = evaluate_transition(
            "citadel/luna",
            RequestDataClassification("internal"),
            "azure",
            "azure-primary",
            "openai",
            "openai-primary",
            principal=self.principal,
            authorization_group="henry-authorized",
            policy=policy,
        )
        self.assertTrue(decision)
        self.assertEqual(
            decision.reason,
            "allowlisted_provider_or_failure_domain_transition",
        )
        self.assertEqual(policy.allowed_transitions, frozenset({rule}))
        with self.assertRaises(FrozenInstanceError):
            decision.allowed = False

    def test_allowlist_is_exact_for_alias_class_and_direction(self):
        policy = CrossProviderPolicy(
            [TransitionRule("citadel/luna", "internal", "azure", "a", "openai", "b")]
        )
        common = dict(
            source_provider="azure",
            source_failure_domain="a",
            destination_provider="openai",
            destination_failure_domain="b",
            principal=self.principal,
            authorization_group="henry-authorized",
            policy=policy,
        )
        self.assertTrue(evaluate_transition("citadel/luna", "internal", **common))
        self.assertFalse(evaluate_transition("citadel/other", "internal", **common))
        self.assertFalse(evaluate_transition("citadel/luna", "confidential", **common))
        self.assertFalse(
            evaluate_transition(
                "citadel/luna",
                "internal",
                **{**common, "destination_provider": "azure"},
            )
        )

    def test_principal_identifier_output_is_hashed_and_never_raw(self):
        raw = "principal-secret-123"
        hashed = hash_principal_identifier(raw)
        self.assertTrue(hashed.startswith("h:"))
        self.assertNotIn(raw, hashed)
        self.assertEqual(hashed, self.principal.principal_hash)
        self.assertNotIn(raw, repr(self.principal))
        decision = evaluate_transition(
            "citadel/luna",
            "internal",
            "azure",
            "a",
            "azure",
            "a",
            principal=self.principal,
            authorization_group="henry-authorized",
        )
        self.assertEqual(decision.to_dict()["principal_hash"], hashed)
        self.assertNotIn(raw, repr(decision))
        self.assertNotIn(raw, str(decision.to_dict()))


if __name__ == "__main__":
    unittest.main()
