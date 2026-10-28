from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from types import MappingProxyType
import unittest

from lmo.config import FailoverCandidate, FailoverPolicy, ModelAlias
from lmo.failover import (
    CandidatePlan,
    CapabilityRequirements,
    CompatibilityDecision,
    classify_status_failure,
    FailureClass,
    FailureReason,
    FailureScope,
    RoutePlanner,
    derive_capability_requirements,
    evaluate_glm53_flash_compatibility,
    plan_route,
    update_failed_domains,
)


class FailoverPlannerTests(unittest.TestCase):
    def _alias(self, *, target="azure/luna", policy=None, fail_closed=False):
        return ModelAlias(
            id="citadel/luna",
            target=target,
            fail_closed=fail_closed,
            failover=policy,
        )

    def _policy(self, *candidates, mode="active", max_attempts=3, deadline_ms=60_000):
        return FailoverPolicy(
            mode=mode,
            candidates=tuple(candidates),
            max_attempts=max_attempts,
            overall_deadline_ms=deadline_ms,
        )

    def test_direct_model_is_an_exact_one_target_legacy_plan(self):
        plan = plan_route("azure/luna", {}, "responses", "trace-direct", 100.0)

        self.assertEqual(plan.requested_model, "azure/luna")
        self.assertEqual(plan.primary_target, "azure/luna")
        self.assertEqual(plan.candidate_evaluations, ())
        self.assertEqual(plan.max_attempts, 1)
        self.assertEqual(plan.dispatchable_targets, ("azure/luna",))

    def test_alias_without_policy_is_an_exact_one_target_legacy_plan(self):
        aliases = {"citadel/luna": self._alias()}

        plan = RoutePlanner.plan("citadel/luna", aliases, "chat_completions", "trace-legacy", 100.0)

        self.assertEqual(plan.requested_model, "citadel/luna")
        self.assertEqual(plan.primary_target, "azure/luna")
        self.assertEqual(plan.candidate_evaluations, ())
        self.assertEqual(plan.max_attempts, 1)
        self.assertEqual(plan.dispatchable_targets, ("azure/luna",))

    def test_fail_closed_alias_bypasses_failover_candidates(self):
        policy = self._policy(
            FailoverCandidate("azure/terra", ("chat_completions",)),
            FailoverCandidate("zai/glm", ("chat_completions",)),
        )

        plan = plan_route(
            "citadel/luna",
            {"citadel/luna": self._alias(policy=policy, fail_closed=True)},
            "chat_completions",
            "trace-fail-closed",
            100.0,
            capability_requirements=self._simple_requirements(),
            candidate_capability_profiles=MappingProxyType(
                {
                    "azure/terra": "exact_passthrough",
                    "zai/glm": "exact_passthrough",
                }
            ),
            failure_domains={
                "azure/terra": "azure",
                "zai/glm": "zai",
            },
        )

        self.assertEqual(plan.failover_mode, "legacy")
        self.assertEqual(plan.primary_target, "azure/luna")
        self.assertEqual(plan.candidate_evaluations, ())
        self.assertEqual(plan.max_attempts, 1)
        self.assertEqual(plan.dispatchable_targets, ("azure/luna",))

    def test_active_plan_preserves_configured_candidate_order_and_chat_api(self):
        policy = self._policy(
            FailoverCandidate("azure/terra", ("responses", "chat_completions")),
            FailoverCandidate("zai/glm", ("chat_completions",)),
            FailoverCandidate("ollama/sol", ("chat_completions",)),
        )

        plan = plan_route(
            "citadel/luna",
            {"citadel/luna": self._alias(policy=policy)},
            "chat_completions",
            "trace-order",
            100.0,
            capability_requirements=self._simple_requirements(),
            candidate_capability_profiles=MappingProxyType(
                {
                    "azure/terra": "exact_passthrough",
                    "zai/glm": "exact_passthrough",
                    "ollama/sol": "exact_passthrough",
                }
            ),
            failure_domains={
                "azure/terra": "azure",
                "zai/glm": "zai",
                "ollama/sol": "ollama",
            },
        )

        self.assertEqual(
            tuple(e.target for e in plan.candidate_evaluations),
            ("azure/terra", "zai/glm", "ollama/sol"),
        )
        self.assertTrue(all(e.eligible for e in plan.candidate_evaluations))
        self.assertEqual(plan.dispatchable_targets, ("azure/luna", "azure/terra", "zai/glm"))
        self.assertEqual(plan.max_attempts, 3)

    def test_responses_retains_luna_and_terra_and_marks_glm_api_unsupported(self):
        policy = self._policy(
            FailoverCandidate("azure/terra", ("chat_completions", "responses")),
            FailoverCandidate("zai/glm", ("chat_completions",)),
        )

        plan = plan_route(
            "citadel/luna",
            {"citadel/luna": self._alias(policy=policy)},
            "responses",
            "trace-responses",
            100.0,
            capability_requirements=self._simple_requirements("responses"),
            candidate_capability_profiles=MappingProxyType(
                {
                    "azure/terra": "exact_passthrough",
                    "zai/glm": "glm53_flash",
                }
            ),
            failure_domains={
                "azure/terra": "azure",
                "zai/glm": "zai",
            },
        )

        terra, glm = plan.candidate_evaluations
        self.assertTrue(terra.eligible)
        self.assertEqual(terra.declared_apis, ("chat_completions", "responses"))
        self.assertFalse(glm.eligible)
        self.assertEqual(glm.skip_reason, "api_unsupported")
        self.assertEqual(plan.dispatchable_targets, ("azure/luna", "azure/terra"))
        self.assertEqual(plan.max_attempts, 3)

    def test_observe_has_no_secondary_dispatch_targets(self):
        policy = self._policy(
            FailoverCandidate("azure/terra", ("responses",)),
            mode="observe",
        )

        plan = plan_route(
            "citadel/luna",
            {"citadel/luna": self._alias(policy=policy)},
            "responses",
            "trace-observe",
            100.0,
            capability_requirements=self._simple_requirements("responses"),
            candidate_capability_profiles=MappingProxyType(
                {"azure/terra": "exact_passthrough"}
            ),
            failure_domains={"azure/terra": "azure"},
        )

        self.assertEqual(plan.dispatchable_targets, ("azure/luna",))
        self.assertTrue(plan.candidate_evaluations[0].eligible)

    def test_deadline_uses_injected_monotonic_now_exactly(self):
        policy = self._policy(deadline_ms=1_000)
        plan = plan_route(
            "citadel/luna",
            {"citadel/luna": self._alias(policy=policy)},
            "chat_completions",
            "trace-deadline",
            123.25,
        )

        self.assertEqual(plan.deadline_at_monotonic, 124.25)

    def test_supplied_trace_id_is_stable_on_plan(self):
        plan = plan_route("citadel/luna", {}, "chat_completions", "caller-trace-id", 100.0)

        self.assertEqual(plan.trace_id, "caller-trace-id")

    def test_legacy_plan_rejects_candidate_evaluations_and_deadline(self):
        legacy = plan_route("citadel/luna", {}, "chat_completions", "trace-legacy", 100.0)
        policy = self._policy(FailoverCandidate("azure/terra", ("chat_completions",)))
        active = plan_route(
            "citadel/luna",
            {"citadel/luna": self._alias(policy=policy)},
            "chat_completions",
            "trace-active",
            100.0,
        )

        with self.assertRaises(ValueError):
            replace(legacy, candidate_evaluations=active.candidate_evaluations)
        with self.assertRaises(ValueError):
            replace(legacy, deadline_at_monotonic=101.0)

    def test_observe_and_active_plans_require_a_deadline(self):
        for mode in ("observe", "active"):
            policy = self._policy(
                FailoverCandidate("azure/terra", ("chat_completions",)),
                mode=mode,
            )
            plan = plan_route(
                "citadel/luna",
                {"citadel/luna": self._alias(policy=policy)},
                "chat_completions",
                f"trace-{mode}",
                100.0,
            )

            with self.subTest(mode=mode):
                with self.assertRaises(ValueError):
                    replace(plan, deadline_at_monotonic=None)

    def test_plan_and_evaluations_are_immutable_value_objects(self):
        policy = self._policy(FailoverCandidate("azure/terra", ("responses",)))
        plan = plan_route(
            "citadel/luna",
            {"citadel/luna": self._alias(policy=policy)},
            "responses",
            "trace-immutable",
            100.0,
            capability_requirements=self._simple_requirements("responses"),
            candidate_capability_profiles=MappingProxyType(
                {"azure/terra": "exact_passthrough"}
            ),
            failure_domains={"azure/terra": "azure"},
        )

        self.assertIsInstance(plan, CandidatePlan)
        self.assertIsInstance(plan.candidate_evaluations, tuple)
        self.assertIsInstance(plan.candidate_evaluations[0].declared_apis, tuple)
        with self.assertRaises(FrozenInstanceError):
            plan.trace_id = "changed"
        with self.assertRaises(FrozenInstanceError):
            plan.candidate_evaluations[0].eligible = False

    def test_capability_requirements_for_simple_text_chat(self):
        requirements = derive_capability_requirements(
            "chat_completions",
            {
                "model": "citadel/luna",
                "messages": [{"role": "user", "content": "private prompt"}],
            },
        )

        self.assertEqual(requirements.api_kind, "chat_completions")
        self.assertFalse(requirements.streaming)
        self.assertEqual(requirements.roles, ("user",))
        self.assertEqual(requirements.content_part_types, ("text",))
        self.assertFalse(requirements.tools)
        self.assertFalse(requirements.functions)
        self.assertFalse(requirements.tool_choice)
        self.assertFalse(requirements.tool_calls)
        self.assertFalse(requirements.tool_result_messages)
        self.assertFalse(requirements.tool_result_items)
        self.assertFalse(requirements.response_format)
        self.assertFalse(requirements.json_schema)
        self.assertFalse(requirements.multimodal)
        self.assertEqual(requirements.alternate_modalities, ())
        self.assertEqual(requirements.sampling_parameter_names, ())
        self.assertEqual(requirements.reasoning_parameter_names, ())
        self.assertFalse(requirements.log_probabilities)
        self.assertFalse(requirements.parallel_tool_calls)
        self.assertEqual(requirements.unknown_top_level_keys, ())
        self.assertEqual(requirements.stateful_reference_fields, ())

    def test_capability_requirements_detect_tools_choices_calls_and_result_messages(self):
        requirements = derive_capability_requirements(
            "chat_completions",
            {
                "model": "citadel/luna",
                "messages": [
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "call-secret",
                                "type": "function",
                                "function": {
                                    "name": "private_tool",
                                    "arguments": "private arguments",
                                },
                            }
                        ],
                    },
                    {"role": "tool", "tool_call_id": "call-secret", "content": "private result"},
                ],
                "tools": [
                    {
                        "type": "function",
                        "function": {"name": "private_tool", "parameters": {"secret": True}},
                    }
                ],
                "functions": [{"name": "private_function", "parameters": {"secret": True}}],
                "tool_choice": {"type": "function", "function": {"name": "private_tool"}},
            },
        )

        self.assertTrue(requirements.tools)
        self.assertTrue(requirements.functions)
        self.assertTrue(requirements.tool_choice)
        self.assertTrue(requirements.tool_calls)
        self.assertTrue(requirements.tool_result_messages)
        self.assertFalse(requirements.tool_result_items)
        self.assertEqual(requirements.roles, ("assistant", "tool"))

    def test_capability_requirements_detect_multimodal_response_format_and_schema(self):
        requirements = derive_capability_requirements(
            "chat_completions",
            {
                "model": "citadel/luna",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "private prompt"},
                            {"type": "image_url", "image_url": {"url": "private image"}},
                            {"type": "input_audio", "input_audio": {"data": "private audio"}},
                        ],
                    }
                ],
                "modalities": ["text", "audio"],
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "private schema",
                        "schema": {"properties": {"secret": {"type": "string"}}},
                    },
                },
            },
        )

        self.assertEqual(requirements.content_part_types, ("image_url", "input_audio", "text"))
        self.assertTrue(requirements.multimodal)
        self.assertEqual(requirements.alternate_modalities, ("audio",))
        self.assertTrue(requirements.response_format)
        self.assertTrue(requirements.json_schema)

    def test_capability_requirements_summarize_sampling_reasoning_and_optional_outputs(self):
        requirements = derive_capability_requirements(
            "responses",
            {
                "model": "citadel/luna",
                "input": "private prompt",
                "temperature": 0.2,
                "top_p": 0.9,
                "max_output_tokens": 123,
                "reasoning_effort": "high",
                "reasoning": {"summary": "private reasoning"},
                "logprobs": True,
                "top_logprobs": 5,
                "parallel_tool_calls": True,
            },
        )

        self.assertEqual(
            requirements.sampling_parameter_names,
            ("max_output_tokens", "temperature", "top_p"),
        )
        self.assertEqual(requirements.reasoning_parameter_names, ("reasoning", "reasoning_effort"))
        self.assertTrue(requirements.log_probabilities)
        self.assertTrue(requirements.parallel_tool_calls)

    def test_capability_requirements_retain_sorted_unknown_keys_without_values(self):
        requirements = derive_capability_requirements(
            "chat_completions",
            {
                "model": "citadel/luna",
                "messages": [],
                "z_vendor_options": {"secret": "private"},
                "x-provider-feature": "private feature",
                "custom_unknown": "private value",
            },
        )

        self.assertEqual(
            requirements.unknown_top_level_keys,
            ("custom_unknown", "x-provider-feature", "z_vendor_options"),
        )
        self.assertEqual(requirements.vendor_specific_keys, requirements.unknown_top_level_keys)

    def test_capability_requirements_mark_recognized_but_unsummarized_fields_nonportable(self):
        fields = {
            "include": ["reasoning.encrypted_content"],
            "metadata": {"tenant": "private tenant"},
            "store": True,
            "service_tier": "flex",
            "background": True,
            "truncation": "auto",
            "prediction": {"type": "content", "content": "private prediction"},
            "prompt_cache_key": "private cache key",
            "safety_identifier": "private safety identifier",
            "stream_options": {"include_usage": True},
            "web_search_options": {"search_context_size": "high"},
            "max_tool_calls": 2,
            "user": "private user",
            "verbosity": "high",
        }

        requirements = derive_capability_requirements(
            "responses",
            {"model": "citadel/luna", "input": "private prompt", **fields},
        )

        self.assertEqual(
            requirements.nonportable_top_level_keys,
            tuple(sorted(fields)),
        )
        self.assertIsInstance(requirements.nonportable_top_level_keys, tuple)

    def test_capability_requirements_mark_cross_api_controls_nonportable(self):
        chat_requirements = derive_capability_requirements(
            "chat_completions",
            {
                "model": "citadel/luna",
                "messages": [{"role": "user", "content": "private prompt"}],
                "input": "responses-only input",
                "instructions": "responses-only instructions",
            },
        )
        responses_requirements = derive_capability_requirements(
            "responses",
            {
                "model": "citadel/luna",
                "input": "private prompt",
                "messages": [{"role": "user", "content": "chat-only message"}],
                "max_tokens": 100,
                "stream_options": {"include_usage": True},
            },
        )

        for field in ("input", "instructions"):
            with self.subTest(api="chat_completions", field=field):
                self.assertIn(field, chat_requirements.nonportable_top_level_keys)
        for field in ("messages", "max_tokens", "stream_options"):
            with self.subTest(api="responses", field=field):
                self.assertIn(field, responses_requirements.nonportable_top_level_keys)

    def test_capability_requirements_mark_malformed_structures_conservatively(self):
        chat_requirements = derive_capability_requirements(
            "chat_completions",
            {
                "model": "citadel/luna",
                "messages": [
                    {
                        "role": "private-role",
                        "content": [{"type": "private-content-part", "text": "private prompt"}],
                    }
                ],
                "modalities": ["text", "private-modality"],
            },
        )
        chat_container_requirements = derive_capability_requirements(
            "chat_completions",
            {"model": "citadel/luna", "messages": {"role": "user", "content": "private prompt"}},
        )
        responses_requirements = derive_capability_requirements(
            "responses",
            {
                "model": "citadel/luna",
                "input": [{"type": "private-item-type", "role": "user", "content": "private prompt"}],
                "modalities": "private-modalities",
            },
        )
        responses_container_requirements = derive_capability_requirements(
            "responses",
            {"model": "citadel/luna", "input": 42},
        )

        for field in ("roles", "content_part_types", "modalities"):
            with self.subTest(api="chat_completions", field=field):
                self.assertIn(field, chat_requirements.malformed_fields)
        self.assertIn("messages", chat_container_requirements.malformed_fields)
        self.assertIn("item_types", responses_requirements.malformed_fields)
        self.assertIn("modalities", responses_requirements.malformed_fields)
        self.assertIn("input", responses_container_requirements.malformed_fields)

        for requirements in (
            chat_requirements,
            chat_container_requirements,
            responses_requirements,
            responses_container_requirements,
        ):
            self.assertIsInstance(requirements.malformed_fields, tuple)
            self.assertTrue(requirements.malformed_fields)
            self.assertTrue(requirements.multimodal)

    def test_capability_requirements_new_markers_never_retain_private_values_in_repr(self):
        requirements = derive_capability_requirements(
            "responses",
            {
                "model": "citadel/luna",
                "input": [{"type": "private-item-type", "content": "private prompt"}],
                "metadata": {"secret_metadata": "private metadata"},
                "prediction": {"content": "private prediction"},
                "prompt_cache_key": "private cache key",
                "safety_identifier": "private safety identifier",
            },
        )

        rendered = repr(requirements)
        for private_value in (
            "private prompt",
            "private metadata",
            "private prediction",
            "private cache key",
            "private safety identifier",
            "private-item-type",
            "secret_metadata",
        ):
            self.assertNotIn(private_value, rendered)
        self.assertEqual(
            requirements.nonportable_top_level_keys,
            ("metadata", "prediction", "prompt_cache_key", "safety_identifier"),
        )
        self.assertEqual(requirements.malformed_fields, ("item_types",))

    def test_capability_requirements_detect_responses_string_input(self):
        requirements = derive_capability_requirements(
            "responses",
            {"model": "citadel/luna", "input": "private prompt"},
        )

        self.assertEqual(requirements.api_kind, "responses")
        self.assertEqual(requirements.content_part_types, ("text",))
        self.assertEqual(requirements.roles, ())

    def test_capability_requirements_detect_typed_responses_input_and_stateful_references(self):
        requirements = derive_capability_requirements(
            "responses",
            {
                "model": "citadel/luna",
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "private prompt"},
                            {"type": "input_file", "file_id": "private file"},
                        ],
                    },
                    {
                        "type": "function_call",
                        "call_id": "private call",
                        "name": "private function",
                        "arguments": "private arguments",
                    },
                    {
                        "type": "function_call_output",
                        "call_id": "private call",
                        "output": "private output",
                    },
                ],
                "previous_response_id": "private response",
                "conversation": "private conversation",
                "thread_id": "private thread",
            },
        )

        self.assertEqual(requirements.roles, ("user",))
        self.assertEqual(requirements.content_part_types, ("input_file", "input_text"))
        self.assertTrue(requirements.multimodal)
        self.assertTrue(requirements.tool_calls)
        self.assertTrue(requirements.tool_result_items)
        self.assertEqual(
            requirements.stateful_reference_fields,
            ("conversation", "previous_response_id", "thread_id"),
        )
        self.assertEqual(requirements.unknown_top_level_keys, ())

    def test_capability_requirements_are_immutable_and_retain_no_request_values(self):
        payload = {
            "model": "citadel/luna",
            "messages": [{"role": "user", "content": "private prompt"}],
            "tools": [
                {
                    "type": "function",
                    "function": {"name": "private tool", "parameters": {"secret": True}},
                }
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "private schema", "schema": {"secret": "private"}},
            },
            "x-private": "private metadata",
        }
        original = deepcopy(payload)

        requirements = derive_capability_requirements("chat_completions", payload)

        self.assertIsInstance(requirements, CapabilityRequirements)
        self.assertEqual(payload, original)
        self.assertIsInstance(requirements.roles, tuple)
        self.assertIsInstance(requirements.content_part_types, tuple)
        self.assertIsInstance(requirements.unknown_top_level_keys, tuple)
        with self.assertRaises(FrozenInstanceError):
            requirements.streaming = True
        with self.assertRaises(FrozenInstanceError):
            requirements.roles += ("assistant",)
        rendered = repr(requirements)
        for private_value in (
            "private prompt",
            "private tool",
            "private schema",
            "private metadata",
            "secret",
        ):
            self.assertNotIn(private_value, rendered)

    def test_capability_requirements_reject_invalid_api_kind_and_payload(self):
        with self.assertRaises(ValueError):
            derive_capability_requirements("completions", {})
        with self.assertRaises(TypeError):
            derive_capability_requirements("responses", [])

    def _glm_requirements(self, *, api_kind="chat_completions", **overrides):
        payload = {
            "model": "zai/glm-5.3-flash",
            "messages": [{"role": "user", "content": "private prompt"}],
        }
        payload.update(overrides)
        return derive_capability_requirements(api_kind, payload)

    def _assert_glm_incompatible(self, requirements, reason="capability_unsupported"):
        decision = evaluate_glm53_flash_compatibility(requirements)
        self.assertIsInstance(decision, CompatibilityDecision)
        self.assertFalse(decision.eligible)
        self.assertFalse(decision.compatible)
        self.assertEqual(decision.reason, reason)

    def test_glm53_flash_rejects_text_part_lists(self):
        requirements = self._glm_requirements(
            messages=[
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "private prompt"}],
                }
            ],
        )

        self._assert_glm_incompatible(requirements)

    def test_glm53_flash_rejects_structured_text_input_output_and_refusal_parts(self):
        for part_type in ("input_text", "output_text", "refusal"):
            with self.subTest(part_type=part_type):
                requirements = self._glm_requirements(
                    messages=[
                        {
                            "role": "user",
                            "content": [{"type": part_type, "text": "private prompt"}],
                        }
                    ],
                )

                self._assert_glm_incompatible(requirements)

    def test_glm53_flash_rejects_nested_vendor_extension(self):
        requirements = self._glm_requirements(
            messages=[
                {
                    "role": "user",
                    "vendor_extension": {"private": "private extension"},
                    "content": [
                        {
                            "type": "text",
                            "text": "private prompt",
                            "vendor_extension": {"private": "private part"},
                        }
                    ],
                }
            ],
        )

        self._assert_glm_incompatible(requirements)
        self.assertIn("unsupported_nested_message_keys", requirements.malformed_fields)
        self.assertNotIn("private extension", repr(requirements))

    def test_glm53_flash_rejects_assistant_audio_and_refusal_semantics(self):
        requirements = self._glm_requirements(
            messages=[
                {
                    "role": "assistant",
                    "content": "private response",
                    "audio": {"private": "private audio"},
                }
            ],
        )
        self._assert_glm_incompatible(requirements)
        self.assertIn("assistant_audio", requirements.malformed_fields)
        self.assertNotIn("private audio", repr(requirements))

        requirements = self._glm_requirements(
            messages=[
                {
                    "role": "assistant",
                    "content": "private response",
                    "refusal": "private refusal",
                }
            ],
        )
        self._assert_glm_incompatible(requirements)
        self.assertIn("assistant_refusal", requirements.malformed_fields)
        self.assertNotIn("private refusal", repr(requirements))

    def test_glm53_flash_rejects_user_audio_and_refusal_message_fields(self):
        requirements = self._glm_requirements(
            messages=[
                {
                    "role": "user",
                    "content": "private prompt",
                    "audio": {"private": "private audio"},
                }
            ],
        )
        self._assert_glm_incompatible(requirements)
        self.assertIn("assistant_audio", requirements.malformed_fields)
        self.assertNotIn("private audio", repr(requirements))

        requirements = self._glm_requirements(
            messages=[
                {
                    "role": "user",
                    "content": "private prompt",
                    "refusal": "private refusal",
                }
            ],
        )
        self._assert_glm_incompatible(requirements)
        self.assertIn("assistant_refusal", requirements.malformed_fields)
        self.assertNotIn("private refusal", repr(requirements))

    def test_glm53_flash_rejects_empty_or_missing_messages(self):
        for payload in (
            {"model": "zai/glm-5.3-flash", "messages": []},
            {"model": "zai/glm-5.3-flash"},
        ):
            with self.subTest(payload=payload):
                requirements = derive_capability_requirements(
                    "chat_completions", payload
                )

                self._assert_glm_incompatible(requirements)

    def test_glm53_flash_rejects_chat_messages_without_usable_string_content(self):
        for content in (None, [], {}, 7):
            with self.subTest(content=content):
                requirements = self._glm_requirements(
                    messages=[{"role": "user", "content": content}],
                )

                self._assert_glm_incompatible(requirements)

    def test_glm53_flash_accepts_multiple_plain_string_messages(self):
        requirements = self._glm_requirements(
            messages=[
                {"role": "system", "content": "private system"},
                {"role": "user", "content": "private prompt"},
                {"role": "assistant", "content": "private response"},
            ],
        )

        decision = evaluate_glm53_flash_compatibility(requirements)

        self.assertEqual(requirements._chat_content_state, "string_only")
        self.assertTrue(decision.eligible)
        self.assertTrue(decision.compatible)

    def test_glm53_flash_content_state_repr_contains_no_request_values(self):
        requirements = self._glm_requirements(
            messages=[
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "private prompt"}],
                }
            ],
        )

        rendered = repr(requirements)

        self.assertNotIn("private prompt", rendered)
        with self.assertRaises(FrozenInstanceError):
            requirements._chat_content_state = "string_only"

    def test_glm53_flash_simple_chat_is_eligible_and_compatible(self):
        requirements = self._glm_requirements()

        decision = evaluate_glm53_flash_compatibility(requirements)

        self.assertTrue(decision.eligible)
        self.assertTrue(decision.compatible)
        self.assertEqual(decision.reason, "compatible")

    def test_glm53_flash_accepts_only_system_user_and_assistant_roles(self):
        for role in ("system", "user", "assistant"):
            with self.subTest(role=role):
                requirements = derive_capability_requirements(
                    "chat_completions",
                    {
                        "model": "zai/glm-5.3-flash",
                        "messages": [{"role": role, "content": "private prompt"}],
                    },
                )
                decision = evaluate_glm53_flash_compatibility(requirements)
                self.assertTrue(decision.compatible)

        developer = self._glm_requirements(
            messages=[{"role": "developer", "content": "private prompt"}],
        )
        self._assert_glm_incompatible(developer)

    def test_glm53_flash_rejects_responses_api(self):
        requirements = self._glm_requirements(api_kind="responses", input="private prompt")

        self._assert_glm_incompatible(requirements, reason="api_unsupported")

    def test_glm53_flash_rejects_tools_functions_choices_calls_and_results(self):
        requirements = self._glm_requirements(
            messages=[
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "private call id",
                            "type": "function",
                            "function": {
                                "name": "private function",
                                "arguments": "private arguments",
                            },
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "private call id",
                    "content": "private result",
                },
            ],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "private tool",
                        "parameters": {"private": True},
                    },
                }
            ],
            functions=[{"name": "private function", "parameters": {"private": True}}],
            tool_choice={"type": "function", "function": {"name": "private tool"}},
        )

        self.assertTrue(requirements.tools)
        self.assertTrue(requirements.functions)
        self.assertTrue(requirements.tool_choice)
        self.assertTrue(requirements.tool_calls)
        self.assertTrue(requirements.tool_result_messages)
        self._assert_glm_incompatible(requirements)

    def test_glm53_flash_rejects_multimodal_modalities_and_output_formats(self):
        requirements = self._glm_requirements(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "private prompt"},
                        {"type": "image_url", "image_url": {"url": "private image"}},
                    ],
                }
            ],
            modalities=["text", "audio"],
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "private schema",
                    "schema": {"properties": {"private": {"type": "string"}}},
                },
            },
        )

        self.assertTrue(requirements.multimodal)
        self.assertTrue(requirements.response_format)
        self.assertTrue(requirements.json_schema)
        self._assert_glm_incompatible(requirements)

    def test_glm53_flash_rejects_unknown_nonportable_stateful_and_malformed_fields(self):
        cases = {
            "unknown": self._glm_requirements(x_private="private value"),
            "non_string_key": derive_capability_requirements(
                "chat_completions",
                {
                    "model": "zai/glm-5.3-flash",
                    "messages": [{"role": "user", "content": "private prompt"}],
                    7: "private value",
                },
            ),
            "nonportable": self._glm_requirements(
                metadata={"private key": "private value"},
            ),
            "stateful": self._glm_requirements(previous_response_id="private response id"),
            "malformed": self._glm_requirements(
                messages=[
                    {
                        "role": "user",
                        "content": [{"text": "private prompt"}],
                    }
                ],
            ),
        }

        for name, requirements in cases.items():
            with self.subTest(reason=name):
                self._assert_glm_incompatible(requirements)

    def test_glm53_flash_rejects_reasoning_logprobs_and_parallel_tools(self):
        requirements = self._glm_requirements(
            reasoning_effort="high",
            logprobs=True,
            top_logprobs=5,
            parallel_tool_calls=True,
        )

        self.assertTrue(requirements.reasoning_parameter_names)
        self.assertTrue(requirements.log_probabilities)
        self.assertTrue(requirements.parallel_tool_calls)
        self._assert_glm_incompatible(requirements)

    def test_glm53_flash_accepts_only_portable_sampling_parameters(self):
        requirements = self._glm_requirements(
            temperature=0.2,
            top_p=0.9,
            max_tokens=128,
            stop=["private stop"],
        )

        self.assertEqual(
            requirements.sampling_parameter_names,
            ("max_tokens", "stop", "temperature", "top_p"),
        )
        decision = evaluate_glm53_flash_compatibility(requirements)
        self.assertTrue(decision.compatible)

        for parameter, value in (
            ("frequency_penalty", 0.2),
            ("best_of", 2),
            ("max_completion_tokens", 128),
            ("seed", 7),
            ("top_k", 4),
        ):
            with self.subTest(parameter=parameter):
                self._assert_glm_incompatible(self._glm_requirements(**{parameter: value}))

    def test_glm53_flash_accepts_n_absent_or_exactly_one_only(self):
        absent = self._glm_requirements()
        one = self._glm_requirements(n=1)

        self.assertEqual(absent.n_parameter_state, "absent")
        self.assertEqual(one.n_parameter_state, "one")
        self.assertTrue(evaluate_glm53_flash_compatibility(absent).compatible)
        self.assertTrue(evaluate_glm53_flash_compatibility(one).compatible)

        for value in (2, "1", True, False, 1.0):
            with self.subTest(n=value):
                requirements = self._glm_requirements(n=value)
                self.assertEqual(requirements.n_parameter_state, "unsupported")
                self._assert_glm_incompatible(requirements)

    def test_glm53_compatibility_decision_is_immutable_and_value_free(self):
        requirements = self._glm_requirements(
            messages=[{"role": "user", "content": "private prompt"}],
            n=2,
            metadata={"private": "private metadata"},
            x_private="private unknown",
        )
        decision = evaluate_glm53_flash_compatibility(requirements)

        with self.assertRaises(FrozenInstanceError):
            decision.compatible = True
        rendered = repr(decision)
        for private_value in (
            "private prompt",
            "private metadata",
            "private unknown",
            "2",
        ):
            self.assertNotIn(private_value, rendered)
        self.assertNotIn("__dict__", dir(decision))
        self.assertEqual(
            set(decision.__slots__),
            {"eligible", "compatible", "reason"},
        )

        contradictions = (
            (False, False, "compatible"),
            (True, True, "api_unsupported"),
            (True, True, "capability_unsupported"),
            (True, False, "capability_unsupported"),
            (False, True, "capability_unsupported"),
        )

        for eligible, compatible, reason in contradictions:
            with self.subTest(eligible=eligible, compatible=compatible, reason=reason):
                with self.assertRaises(ValueError):
                    CompatibilityDecision(eligible, compatible, reason)

    def _simple_requirements(self, api_kind="chat_completions", **overrides):
        payload = {
            "model": "citadel/luna",
            "messages": [{"role": "user", "content": "private prompt"}],
        }
        if api_kind == "responses":
            payload = {"model": "citadel/luna", "input": "private prompt"}
        payload.update(overrides)
        return derive_capability_requirements(api_kind, payload)

    def _explicit_plan(self, policy, api_kind, requirements, profiles, *, max_attempts=3, mode="active"):
        alias = self._alias(policy=self._policy(*policy.candidates, mode=mode, max_attempts=max_attempts))
        return plan_route(
            "citadel/luna",
            {"citadel/luna": alias},
            api_kind,
            "trace-capability",
            100.0,
            capability_requirements=requirements,
            candidate_capability_profiles=profiles,
            failure_domains={
                candidate.target: f"fallback-{index}"
                for index, candidate in enumerate(policy.candidates)
            },
        )

    def test_explicit_plan_skips_candidate_when_manifest_entry_is_missing(self):
        policy = self._policy(FailoverCandidate("azure/terra", ("chat_completions",)))
        cases = (
            (self._simple_requirements(), MappingProxyType({})),
            (None, MappingProxyType({"azure/terra": "exact_passthrough"})),
        )

        for requirements, profiles in cases:
            with self.subTest(requirements=requirements, profiles=profiles):
                plan = self._explicit_plan(
                    policy,
                    "chat_completions",
                    requirements,
                    profiles,
                )

                evaluation = plan.candidate_evaluations[0]
                self.assertFalse(evaluation.eligible)
                self.assertEqual(evaluation.skip_reason, "capability_unsupported")
                self.assertEqual(plan.dispatchable_targets, ("azure/luna",))

    def test_exact_passthrough_makes_terra_eligible_for_chat_and_responses(self):
        policy = self._policy(
            FailoverCandidate("azure/terra", ("chat_completions", "responses")),
        )
        profiles = MappingProxyType({"azure/terra": "exact_passthrough"})

        for api_kind in ("chat_completions", "responses"):
            with self.subTest(api_kind=api_kind):
                plan = self._explicit_plan(
                    policy,
                    api_kind,
                    self._simple_requirements(api_kind),
                    profiles,
                )

                self.assertTrue(plan.candidate_evaluations[0].eligible)
                self.assertEqual(plan.dispatchable_targets, ("azure/luna", "azure/terra"))

        exact_with_features = self._explicit_plan(
            policy,
            "chat_completions",
            self._simple_requirements(
                tools=[{"type": "function", "function": {"name": "private tool"}}],
                response_format={"type": "json_schema", "json_schema": {"name": "private schema"}},
            ),
            profiles,
        )
        self.assertTrue(exact_with_features.candidate_evaluations[0].eligible)

    def test_glm53_flash_is_eligible_only_for_accepted_plain_chat(self):
        policy = self._policy(
            FailoverCandidate("zai/glm-5.3-flash", ("chat_completions", "responses")),
        )
        profiles = MappingProxyType({"zai/glm-5.3-flash": "glm53_flash"})

        chat_plan = self._explicit_plan(
            policy,
            "chat_completions",
            self._simple_requirements(),
            profiles,
        )
        responses_plan = self._explicit_plan(
            policy,
            "responses",
            self._simple_requirements("responses"),
            profiles,
        )

        self.assertTrue(chat_plan.candidate_evaluations[0].eligible)
        self.assertFalse(responses_plan.candidate_evaluations[0].eligible)
        self.assertEqual(responses_plan.candidate_evaluations[0].skip_reason, "api_unsupported")

    def test_glm53_flash_skips_tools_and_structured_chat(self):
        policy = self._policy(
            FailoverCandidate("zai/glm-5.3-flash", ("chat_completions",)),
        )
        profiles = MappingProxyType({"zai/glm-5.3-flash": "glm53_flash"})
        cases = (
            {"tools": [{"type": "function", "function": {"name": "private tool"}}]},
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": "private prompt"}],
                    }
                ]
            },
        )

        for overrides in cases:
            with self.subTest(overrides=overrides):
                plan = self._explicit_plan(
                    policy,
                    "chat_completions",
                    self._simple_requirements(**overrides),
                    profiles,
                )

                self.assertFalse(plan.candidate_evaluations[0].eligible)
                self.assertEqual(
                    plan.candidate_evaluations[0].skip_reason,
                    "capability_unsupported",
                )

    def test_api_unsupported_precedes_unknown_profile(self):
        policy = self._policy(
            FailoverCandidate("zai/glm-5.3-flash", ("chat_completions",)),
        )
        plan = self._explicit_plan(
            policy,
            "responses",
            self._simple_requirements("responses"),
            MappingProxyType({"zai/glm-5.3-flash": "not-a-profile"}),
        )

        self.assertEqual(plan.candidate_evaluations[0].skip_reason, "api_unsupported")

    def test_unknown_profile_fails_closed_without_inferring_from_target_name(self):
        policy = self._policy(
            FailoverCandidate("zai/glm-5.3-flash", ("chat_completions",)),
        )
        plan = self._explicit_plan(
            policy,
            "chat_completions",
            self._simple_requirements(),
            MappingProxyType({"zai/glm-5.3-flash": "zai/glm-5.3-flash"}),
        )

        self.assertFalse(plan.candidate_evaluations[0].eligible)
        self.assertEqual(plan.candidate_evaluations[0].skip_reason, "capability_unsupported")
        self.assertEqual(plan.dispatchable_targets, ("azure/luna",))

    def test_capability_skips_preserve_order_and_max_attempts(self):
        policy = self._policy(
            FailoverCandidate("azure/terra", ("chat_completions",)),
            FailoverCandidate("zai/unknown", ("chat_completions",)),
            FailoverCandidate("zai/glm-5.3-flash", ("chat_completions",)),
        )
        plan = self._explicit_plan(
            policy,
            "chat_completions",
            self._simple_requirements(),
            MappingProxyType(
                {
                    "azure/terra": "exact_passthrough",
                    "zai/unknown": "unknown",
                    "zai/glm-5.3-flash": "glm53_flash",
                }
            ),
            max_attempts=2,
        )

        self.assertEqual(
            tuple(evaluation.target for evaluation in plan.candidate_evaluations),
            ("azure/terra", "zai/unknown", "zai/glm-5.3-flash"),
        )
        self.assertTrue(plan.candidate_evaluations[0].eligible)
        self.assertFalse(plan.candidate_evaluations[1].eligible)
        self.assertEqual(plan.candidate_evaluations[1].skip_reason, "capability_unsupported")
        self.assertTrue(plan.candidate_evaluations[2].eligible)
        self.assertEqual(plan.dispatchable_targets, ("azure/luna", "azure/terra"))

    def test_observe_evaluates_capabilities_but_remains_primary_only(self):
        policy = self._policy(
            FailoverCandidate("azure/terra", ("chat_completions",)),
            mode="observe",
        )
        plan = self._explicit_plan(
            policy,
            "chat_completions",
            self._simple_requirements(),
            MappingProxyType({"azure/terra": "exact_passthrough"}),
            mode="observe",
        )

        self.assertTrue(plan.candidate_evaluations[0].eligible)
        self.assertEqual(plan.dispatchable_targets, ("azure/luna",))

    def test_legacy_plan_does_not_require_capability_manifest(self):
        plan = plan_route(
            "citadel/luna",
            {"citadel/luna": self._alias()},
            "chat_completions",
            "trace-legacy-no-manifest",
            100.0,
        )

        self.assertEqual(plan.candidate_evaluations, ())
        self.assertEqual(plan.dispatchable_targets, ("azure/luna",))

    def test_explicit_plan_freezes_profiles_and_keeps_request_values_out(self):
        policy = self._policy(FailoverCandidate("azure/terra", ("chat_completions",)))
        requirements = self._simple_requirements(
            metadata={"tenant": "private metadata"},
            x_private="private unknown",
        )
        profiles = {"azure/terra": "exact_passthrough"}

        plan = self._explicit_plan(
            policy,
            "chat_completions",
            requirements,
            profiles,
        )

        self.assertIs(plan.capability_requirements, requirements)
        self.assertIsInstance(plan.candidate_capability_profiles, MappingProxyType)
        profiles["azure/terra"] = "glm53_flash"
        self.assertEqual(
            plan.candidate_capability_profiles["azure/terra"],
            "exact_passthrough",
        )
        with self.assertRaises(TypeError):
            plan.candidate_capability_profiles["azure/terra"] = "glm53_flash"
        with self.assertRaises(FrozenInstanceError):
            plan.capability_requirements = None

        rendered = repr(plan)
        self.assertNotIn("private metadata", rendered)
        self.assertNotIn("private unknown", rendered)

    def test_failure_types_are_bounded_frozen_and_value_only(self):
        failure = FailureClass()

        self.assertEqual(failure.reason, FailureReason.UNKNOWN)
        self.assertEqual(failure.scope, FailureScope.NONE)
        self.assertFalse(failure.retryable)
        self.assertIsNone(failure.status_code)
        self.assertIsNone(failure.retry_after_ms)
        self.assertFalse(failure.accepted_response)
        self.assertFalse(failure.safety)
        self.assertFalse(failure.safety_denial)
        self.assertFalse(failure.ambiguous)
        self.assertFalse(failure.client_disconnect)
        self.assertEqual(
            {scope.value for scope in FailureScope},
            {"request", "model", "failure_domain", "account", "none"},
        )
        self.assertNotIn("private prompt", repr(failure))
        self.assertNotIn("https://private.example", repr(failure))
        self.assertNotIn("private-token", repr(failure))

        with self.assertRaises(FrozenInstanceError):
            failure.retryable = True
        with self.assertRaises(ValueError):
            FailureClass(scope="private-scope")
        with self.assertRaises(TypeError):
            FailureClass(retryable=1)
        with self.assertRaises(ValueError):
            FailureReason("private-reason")

    def test_failure_class_retains_bounded_outcome_metadata(self):
        failure = FailureClass(
            reason=FailureReason.RATE_LIMIT,
            scope=FailureScope.FAILURE_DOMAIN,
            retryable=True,
            status_code=429,
            retry_after_ms=1500,
            accepted_response=True,
            ambiguous=False,
            safety_denial=False,
            client_disconnect=False,
        )

        self.assertEqual(failure.status_code, 429)
        self.assertEqual(failure.retry_after_ms, 1500)
        self.assertTrue(failure.accepted_response)
        self.assertFalse(failure.safety_denial)
        self.assertFalse(failure.safety)
        self.assertTrue(failure.retryable)
        self.assertNotIn("private prompt", repr(failure))
        self.assertNotIn("private-token", repr(failure))

    def test_failure_class_rejects_non_boolean_flags_and_invalid_retry_metadata(self):
        for field_name in (
            "retryable",
            "accepted_response",
            "ambiguous",
            "safety_denial",
            "client_disconnect",
        ):
            with self.subTest(field_name=field_name):
                with self.assertRaises(TypeError):
                    FailureClass(**{field_name: 1})

        for status_code in (True, 99, 600, 429.0, "429"):
            with self.subTest(status_code=status_code):
                with self.assertRaises((TypeError, ValueError)):
                    FailureClass(status_code=status_code)

        for retry_after_ms in (True, -1, 100.0, "100"):
            with self.subTest(retry_after_ms=retry_after_ms):
                with self.assertRaises((TypeError, ValueError)):
                    FailureClass(retry_after_ms=retry_after_ms)

        valid = FailureClass(status_code=100, retry_after_ms=0)
        self.assertEqual(valid.status_code, 100)
        self.assertEqual(valid.retry_after_ms, 0)
        self.assertEqual(
            FailureClass(status_code=599, retry_after_ms=2**31).retry_after_ms,
            2**31,
        )

    def test_unknown_and_safety_sensitive_failure_classes_are_nonretryable(self):
        cases = (
            FailureClass(reason=FailureReason.UNKNOWN, retryable=True),
            FailureClass(reason=FailureReason.TIMEOUT, retryable=True, safety_denial=True),
            FailureClass(reason=FailureReason.TIMEOUT, retryable=True, ambiguous=True),
            FailureClass(reason=FailureReason.TIMEOUT, retryable=True, client_disconnect=True),
            FailureClass(reason=FailureReason.SAFETY, retryable=True),
            FailureClass(reason=FailureReason.AMBIGUOUS, retryable=True),
            FailureClass(reason=FailureReason.CLIENT_DISCONNECT, retryable=True),
        )

        for failure in cases:
            with self.subTest(failure=failure):
                self.assertFalse(failure.retryable)
                self.assertFalse(failure.safe_to_retry)

    def test_explicitly_terminal_content_auth_and_invalid_request_failures_are_nonretryable(self):
        cases = (
            FailureClass(reason=FailureReason.CONTENT_FILTER, retryable=True),
            FailureClass(reason=FailureReason.AUTH, retryable=True),
            FailureClass(reason=FailureReason.AUTHENTICATION, retryable=True),
            FailureClass(reason=FailureReason.INVALID_REQUEST, retryable=True),
            FailureClass(reason="authentication", retryable=True),
        )

        for failure in cases:
            with self.subTest(failure=failure):
                self.assertFalse(failure.retryable)
                self.assertFalse(failure.safe_to_retry)

    def test_classify_status_code_follows_request_local_retry_policy(self):
        self.assertEqual(
            classify_status_failure(429),
            FailureClass(
                reason=FailureReason.RATE_LIMIT,
                scope=FailureScope.MODEL,
                retryable=True,
                status_code=429,
            ),
        )
        self.assertEqual(
            classify_status_failure(500),
            FailureClass(
                reason=FailureReason.SERVER_ERROR,
                scope=FailureScope.MODEL,
                retryable=True,
                status_code=500,
            ),
        )
        self.assertEqual(
            classify_status_failure(502),
            FailureClass(
                reason=FailureReason.UPSTREAM_ERROR,
                scope=FailureScope.FAILURE_DOMAIN,
                retryable=True,
                status_code=502,
            ),
        )
        self.assertEqual(
            classify_status_failure(401),
            FailureClass(
                reason=FailureReason.AUTH,
                scope=FailureScope.ACCOUNT,
                retryable=False,
                status_code=401,
            ),
        )

    def test_status_classification_is_fail_closed_after_commit(self):
        self.assertEqual(
            classify_status_failure(502, before_commit=False),
            FailureClass(
                reason=FailureReason.UPSTREAM_ERROR,
                scope=FailureScope.FAILURE_DOMAIN,
                retryable=False,
                status_code=502,
            ),
        )

    def test_status_classification_preserves_known_retry_after_metadata(self):
        failure = classify_status_failure(
            429,
            retry_after_ms=1500,
        )

        self.assertEqual(failure.retry_after_ms, 1500)
        self.assertTrue(failure.retryable)
        self.assertTrue(failure.safe_to_retry)

    def test_update_failed_domains_accepts_set_inputs(self):
        failed = {"existing"}
        failure = FailureClass(
            reason=FailureReason.TIMEOUT,
            scope=FailureScope.FAILURE_DOMAIN,
            retryable=True,
        )

        updated = update_failed_domains(failed, "azure", failure)

        self.assertEqual(updated, frozenset({"existing", "azure"}))
        self.assertEqual(failed, {"existing"})

    def test_retryable_failure_domain_adds_only_attempted_domain_immutably(self):
        failed = frozenset({"existing"})
        failure = FailureClass(
            reason=FailureReason.TIMEOUT,
            scope=FailureScope.FAILURE_DOMAIN,
            retryable=True,
        )

        updated = update_failed_domains(failed, "azure", failure)

        self.assertIsInstance(updated, frozenset)
        self.assertEqual(updated, frozenset({"existing", "azure"}))
        self.assertEqual(failed, frozenset({"existing"}))
        self.assertIsNot(updated, failed)

    def test_non_domain_unknown_safety_ambiguous_and_disconnect_failures_do_not_add(self):
        cases = (
            FailureClass(reason=FailureReason.TIMEOUT, scope=FailureScope.REQUEST, retryable=True),
            FailureClass(reason=FailureReason.TIMEOUT, scope=FailureScope.MODEL, retryable=True),
            FailureClass(reason=FailureReason.TIMEOUT, scope=FailureScope.ACCOUNT, retryable=True),
            FailureClass(reason=FailureReason.TIMEOUT, scope=FailureScope.NONE, retryable=True),
            FailureClass(reason=FailureReason.UNKNOWN, scope=FailureScope.FAILURE_DOMAIN),
            FailureClass(reason=FailureReason.SAFETY, scope=FailureScope.FAILURE_DOMAIN),
            FailureClass(reason=FailureReason.AMBIGUOUS, scope=FailureScope.FAILURE_DOMAIN),
            FailureClass(reason=FailureReason.CLIENT_DISCONNECT, scope=FailureScope.FAILURE_DOMAIN),
        )

        for failure in cases:
            with self.subTest(failure=failure):
                self.assertEqual(
                    update_failed_domains(frozenset(), "azure", failure),
                    frozenset(),
                )
        self.assertEqual(update_failed_domains(frozenset(), "azure", object()), frozenset())

    def test_retryable_azure_failure_skips_terra_and_selects_compatible_glm_chat(self):
        policy = self._policy(
            FailoverCandidate("azure/terra", ("chat_completions",)),
            FailoverCandidate("zai/glm-5.3-flash", ("chat_completions",)),
        )

        plan = plan_route(
            "citadel/luna",
            {"citadel/luna": self._alias(policy=policy)},
            "chat_completions",
            "trace-failure-domain",
            100.0,
            capability_requirements=self._simple_requirements(),
            candidate_capability_profiles={
                "azure/terra": "exact_passthrough",
                "zai/glm-5.3-flash": "glm53_flash",
            },
            failure_domains={
                "azure/luna": "azure",
                "azure/terra": "azure",
                "zai/glm-5.3-flash": "zai",
            },
            failed_domains=frozenset({"azure"}),
        )

        terra, glm = plan.candidate_evaluations
        self.assertEqual(terra.skip_reason, "same_failure_domain")
        self.assertTrue(glm.eligible)
        self.assertEqual(plan.dispatchable_targets, ("azure/luna", "zai/glm-5.3-flash"))

    def test_luna_model_failure_does_not_mark_azure_domain_failed(self):
        failure = FailureClass(
            reason=FailureReason.TIMEOUT,
            scope=FailureScope.MODEL,
            retryable=True,
        )
        failed = update_failed_domains(frozenset(), "azure", failure)
        policy = self._policy(
            FailoverCandidate("azure/terra", ("chat_completions",)),
        )

        plan = plan_route(
            "citadel/luna",
            {"citadel/luna": self._alias(policy=policy)},
            "chat_completions",
            "trace-model-failure",
            100.0,
            capability_requirements=self._simple_requirements(),
            candidate_capability_profiles={"azure/terra": "exact_passthrough"},
            failure_domains={"azure/luna": "azure", "azure/terra": "azure"},
            failed_domains=failed,
        )

        self.assertEqual(failed, frozenset())
        self.assertTrue(plan.candidate_evaluations[0].eligible)
        self.assertEqual(plan.dispatchable_targets, ("azure/luna", "azure/terra"))

    def test_responses_failed_azure_skips_terra_before_glm_api_unsupported(self):
        policy = self._policy(
            FailoverCandidate("azure/terra", ("chat_completions", "responses")),
            FailoverCandidate("zai/glm-5.3-flash", ("chat_completions",)),
        )

        plan = plan_route(
            "citadel/luna",
            {"citadel/luna": self._alias(policy=policy)},
            "responses",
            "trace-responses-failure-domain",
            100.0,
            capability_requirements=self._simple_requirements("responses"),
            candidate_capability_profiles={
                "azure/terra": "exact_passthrough",
                "zai/glm-5.3-flash": "glm53_flash",
            },
            failure_domains={"azure/luna": "azure", "azure/terra": "azure"},
            failed_domains=frozenset({"azure"}),
        )

        terra, glm = plan.candidate_evaluations
        self.assertEqual(terra.skip_reason, "same_failure_domain")
        self.assertEqual(glm.skip_reason, "api_unsupported")
        self.assertEqual(plan.dispatchable_targets, ("azure/luna",))

    def test_failure_filter_runs_after_api_and_capability_precedence(self):
        policy = self._policy(
            FailoverCandidate("api-first", ("chat_completions",)),
            FailoverCandidate("capability-first", ("responses",)),
            FailoverCandidate("domain-last", ("responses",)),
        )

        plan = plan_route(
            "citadel/luna",
            {"citadel/luna": self._alias(policy=policy)},
            "responses",
            "trace-precedence",
            100.0,
            capability_requirements=self._simple_requirements("responses"),
            candidate_capability_profiles={
                "capability-first": "unknown",
                "domain-last": "exact_passthrough",
            },
            failure_domains={
                "azure/luna": "azure",
                "api-first": "azure",
                "capability-first": "azure",
                "domain-last": "azure",
            },
            failed_domains=frozenset({"azure"}),
        )

        api, capability, domain = plan.candidate_evaluations
        self.assertEqual(api.skip_reason, "api_unsupported")
        self.assertEqual(capability.skip_reason, "capability_unsupported")
        self.assertEqual(domain.skip_reason, "same_failure_domain")

    def test_missing_or_invalid_domain_for_eligible_candidate_is_rejected(self):
        policy = self._policy(FailoverCandidate("azure/terra", ("chat_completions",)))
        common = {
            "requested_model": "citadel/luna",
            "aliases": {"citadel/luna": self._alias(policy=policy)},
            "api_kind": "chat_completions",
            "trace_id": "trace-domain-validation",
            "now_monotonic": 100.0,
            "capability_requirements": self._simple_requirements(),
            "candidate_capability_profiles": {"azure/terra": "exact_passthrough"},
            "failed_domains": frozenset(),
        }

        with self.assertRaises(ValueError):
            plan_route(**common, failure_domains={"azure/luna": "azure"})
        with self.assertRaises(ValueError):
            plan_route(
                **common,
                failure_domains={"azure/luna": "azure", "azure/terra": "not a domain"},
            )

    def test_eligible_candidate_requires_domain_with_an_empty_failed_set(self):
        policy = self._policy(FailoverCandidate("azure/terra", ("chat_completions",)))

        with self.assertRaises(ValueError):
            plan_route(
                "citadel/luna",
                {"citadel/luna": self._alias(policy=policy)},
                "chat_completions",
                "trace-domain-required",
                100.0,
                capability_requirements=self._simple_requirements(),
                candidate_capability_profiles={"azure/terra": "exact_passthrough"},
                failure_domains=None,
                failed_domains=frozenset(),
            )

    def test_api_and_capability_skips_keep_precedence_without_domain_lookup(self):
        policy = self._policy(
            FailoverCandidate("api-skipped", ("chat_completions",)),
            FailoverCandidate("capability-skipped", ("responses",)),
        )

        plan = plan_route(
            "citadel/luna",
            {"citadel/luna": self._alias(policy=policy)},
            "responses",
            "trace-skipped-domain",
            100.0,
            capability_requirements=self._simple_requirements("responses"),
            candidate_capability_profiles={"capability-skipped": "unknown"},
            failure_domains={
                "api-skipped": "not a domain",
                "capability-skipped": "also not a domain",
            },
            failed_domains=frozenset(),
        )

        api, capability = plan.candidate_evaluations
        self.assertEqual(api.skip_reason, "api_unsupported")
        self.assertEqual(capability.skip_reason, "capability_unsupported")

    def test_failure_domain_inputs_are_snapshotted_and_exposed_immutably(self):
        policy = self._policy(FailoverCandidate("azure/terra", ("chat_completions",)))
        failure_domains = {"azure/luna": "azure", "azure/terra": "azure"}
        plan = plan_route(
            "citadel/luna",
            {"citadel/luna": self._alias(policy=policy)},
            "chat_completions",
            "trace-domain-snapshot",
            100.0,
            capability_requirements=self._simple_requirements(),
            candidate_capability_profiles={"azure/terra": "exact_passthrough"},
            failure_domains=failure_domains,
            failed_domains=frozenset({"other"}),
        )

        failure_domains["azure/terra"] = "other"
        self.assertEqual(plan.failure_domains["azure/terra"], "azure")
        self.assertIsInstance(plan.failure_domains, MappingProxyType)
        self.assertIsInstance(plan.failed_domains, frozenset)
        with self.assertRaises(TypeError):
            plan.failure_domains["azure/terra"] = "other"
        with self.assertRaises(FrozenInstanceError):
            plan.failed_domains = frozenset()


if __name__ == "__main__":
    unittest.main()
