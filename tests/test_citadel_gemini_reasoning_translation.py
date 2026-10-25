"""Translation tests for the Gemini ``thinkingConfig`` helper in Citadel.

Citadel accepts ``reasoning: { effort, summary }`` from the caller (and several
legacy top-level shapes) but until recently silently dropped the dial when
routing to a ``google-generative-ai`` upstream — Gemini uses a different
``generationConfig.thinkingConfig`` envelope. Most Gemini routes use an
explicit ``thinkingBudget`` integer; exact Gemini 3.7/3.8 Flash routes use
native ``thinkingLevel`` values. These tests pin the mapping so it cannot
regress.

The tests are pure function calls against the helper — no network, no config,
no fixtures. They mirror the style of ``test_citadel_tool_translation_self.py``
so a Hermes-only shell can run them with stock ``pytest``.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# Make ``lmo`` importable without requiring an editable install — same trick
# the other self-contained tests in this directory use.
_TEST_FILE = Path(__file__).resolve()
_PROJECT_ROOT = _TEST_FILE.parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))
os.chdir(_PROJECT_ROOT)

from lmo.server import _gemini_thinking_config_from_chat_body  # noqa: E402


# ---------------------------------------------------------------------------
# Reasoning-effort -> thinkingBudget mapping
# ---------------------------------------------------------------------------

def test_off_yields_no_thinking_config():
    """``reasoning.effort = "off"`` is the explicit opt-out — no merge."""
    assert _gemini_thinking_config_from_chat_body({"reasoning": {"effort": "off"}}) == {}


def test_enabled_false_yields_no_thinking_config():
    """``enabled: false`` matches the upstream openAI/off shape — no merge."""
    assert _gemini_thinking_config_from_chat_body({"reasoning": {"enabled": False}}) == {}


def test_minimal_to_zero_budget():
    """``minimal`` maps to a 0-token thinkingBudget (disables budgeted thinking)."""
    out = _gemini_thinking_config_from_chat_body({"reasoning": {"effort": "minimal"}})
    assert out == {"thinkingBudget": 0, "includeThoughts": False}, out


def test_low_to_512():
    out = _gemini_thinking_config_from_chat_body({"reasoning": {"effort": "low"}})
    assert out["thinkingBudget"] == 512, out
    assert out["includeThoughts"] is False, out


def test_medium_to_2048():
    out = _gemini_thinking_config_from_chat_body({"reasoning": {"effort": "medium"}})
    assert out["thinkingBudget"] == 2048, out
    assert out["includeThoughts"] is False, out


def test_high_to_8192():
    out = _gemini_thinking_config_from_chat_body({"reasoning": {"effort": "high"}})
    assert out["thinkingBudget"] == 8192, out
    assert out["includeThoughts"] is False, out


def test_xhigh_to_16384():
    out = _gemini_thinking_config_from_chat_body({"reasoning": {"effort": "xhigh"}})
    assert out["thinkingBudget"] == 16384, out
    assert out["includeThoughts"] is False, out


def test_max_to_32768():
    out = _gemini_thinking_config_from_chat_body({"reasoning": {"effort": "max"}})
    assert out["thinkingBudget"] == 32768, out
    assert out["includeThoughts"] is False, out


# ---------------------------------------------------------------------------
# Exact Gemini 3.7/3.8 Flash route models use native thinkingLevel
# ---------------------------------------------------------------------------

def test_gemini_37_38_flash_use_native_thinking_levels():
    for route_model in ("gemini-3.7-flash", "gemini-3.8-flash"):
        for effort, level in {"low": "LOW", "medium": "MEDIUM", "high": "HIGH"}.items():
            out = _gemini_thinking_config_from_chat_body(
                {"reasoning": {"effort": effort}},
                route_model=route_model,
            )
            assert out == {"thinkingLevel": level, "includeThoughts": False}, (route_model, effort, out)


def test_gemini_37_38_flash_native_levels_preserve_include_thoughts():
    out = _gemini_thinking_config_from_chat_body(
        {"reasoning": {"effort": "high", "summary": "auto"}},
        route_model="gemini-3.8-flash",
    )
    assert out == {"thinkingLevel": "HIGH", "includeThoughts": True}


def test_gemini_37_38_flash_omit_unsupported_thinking_levels():
    for route_model in ("gemini-3.7-flash", "gemini-3.8-flash"):
        for effort in ("minimal", "xhigh", "max"):
            out = _gemini_thinking_config_from_chat_body(
                {"reasoning": {"effort": effort}},
                route_model=route_model,
            )
            assert out == {}, (route_model, effort, out)


def test_only_exact_gemini_37_38_flash_models_use_native_levels():
    out = _gemini_thinking_config_from_chat_body(
        {"reasoning": {"effort": "high"}},
        route_model="gemini-3.8-flash-lite",
    )
    assert out == {"thinkingBudget": 8192, "includeThoughts": False}, out


# ---------------------------------------------------------------------------
# Input shapes — make sure we use the same extractor the rest of Citadel uses
# ---------------------------------------------------------------------------

def test_no_reasoning_field_yields_no_thinking_config():
    """Body without a reasoning dial: no thinkingConfig gets emitted."""
    assert _gemini_thinking_config_from_chat_body({"messages": [{"role": "user", "content": "hi"}]}) == {}


def test_top_level_thinking_field_also_works():
    """``body["thinking"]`` is one of the legacy top-level shapes
    ``_reasoning_effort_from_chat_body`` already normalizes — high -> 8192."""
    assert _gemini_thinking_config_from_chat_body({"thinking": "high"})["thinkingBudget"] == 8192


# ---------------------------------------------------------------------------
# includeThoughts gating
# ---------------------------------------------------------------------------

def test_summary_detailed_sets_include_thoughts_true():
    out = _gemini_thinking_config_from_chat_body(
        {"reasoning": {"effort": "high", "summary": "detailed"}}
    )
    assert out == {"thinkingBudget": 8192, "includeThoughts": True}, out


def test_summary_auto_sets_include_thoughts_true():
    out = _gemini_thinking_config_from_chat_body(
        {"reasoning": {"effort": "high", "summary": "auto"}}
    )
    assert out == {"thinkingBudget": 8192, "includeThoughts": True}, out


def test_summary_off_keeps_include_thoughts_false():
    out = _gemini_thinking_config_from_chat_body(
        {"reasoning": {"effort": "high", "summary": "off"}}
    )
    assert out == {"thinkingBudget": 8192, "includeThoughts": False}, out


if __name__ == "__main__":
    # Allow direct invocation the same way test_citadel_tool_translation_self.py does.
    test_off_yields_no_thinking_config()
    test_enabled_false_yields_no_thinking_config()
    test_minimal_to_zero_budget()
    test_low_to_512()
    test_medium_to_2048()
    test_high_to_8192()
    test_xhigh_to_16384()
    test_max_to_32768()
    test_gemini_37_38_flash_use_native_thinking_levels()
    test_gemini_37_38_flash_native_levels_preserve_include_thoughts()
    test_gemini_37_38_flash_omit_unsupported_thinking_levels()
    test_only_exact_gemini_37_38_flash_models_use_native_levels()
    test_no_reasoning_field_yields_no_thinking_config()
    test_top_level_thinking_field_also_works()
    test_summary_detailed_sets_include_thoughts_true()
    test_summary_auto_sets_include_thoughts_true()
    test_summary_off_keeps_include_thoughts_false()
    print("all green")
