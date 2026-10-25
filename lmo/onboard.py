"""`citadel model onboard <id>` — structured discovery + config-stub generation.

Citadel has a long-standing gap: when a new model is added to an upstream
endpoint, an operator has to hand-edit ``config/enterprise.example.json``
with the right ``policies`` entry, context window, max output tokens, and so
on. The ``catalog`` command tells you what's *already* configured; this
module answers the next question — "I'm about to add this model — what does
the upstream actually expose, and what should its stub config look like?"

The command runs five short-lived probes against the live endpoint:

  Phase A — Reachability & basics   (GET ``/v1/models``)
  Phase B — Reasoning-dial detection (one minimal ``chat/completions`` /
            ``responses`` / ``messages`` / ``generateContent`` per known
            reasoning shape)
  Phase C — Window & token ceiling  (read provider metadata)
  Phase D — Modalities & features   (best-effort probes; rejected shapes
            classified ``not supported``, never fabricated)
  Phase E — Pricing                 (``pricing.prompt`` / ``pricing.completion``
            on the model record if the endpoint publishes it, otherwise a
            per-provider link to the vendor pricing page)

It then prints a JSON-stub of the proposed policy entry. By default it does
**not** touch the live config. With ``--apply --yes`` it writes atomically
(write-to-temp + ``os.replace``), preserving ``<config>.bak-<UTC-ts>``.

Design contract for future agents:

* Every probe is timeboxed (default 30s; tests can override via
  ``probe_timeout_seconds``). A hung upstream MUST NOT hang the CLI.
* Phases report what they actually observed. ``UNKNOWN`` is a valid answer.
* The apply gate requires both ``--apply`` and ``--yes``. Either flag alone
  prints the proposal and exits non-zero (or prompts, if the tty supports it).
* Pure stdlib. No new dependencies.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .auth import auth_headers
from .config import EndpointConfig, LMOConfig


# ---------------------------------------------------------------------------
# Public dataclasses — the orchestrator returns these; the CLI prints them.
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PhaseResult:
    """One labelled phase outcome.

    ``status`` is one of ``"ok"``, ``"partial"``, ``"unreachable"``,
    ``"skipped"``. ``details`` is a list of human-readable lines that the
    CLI prints verbatim under the phase heading. ``data`` is the
    structured subset that the stub synthesiser reads (so Phase C
    populates ``context_window`` / ``max_output_tokens`` and Phase E
    populates ``pricing``).
    """

    name: str
    status: str
    details: list[str] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class OnboardReport:
    model_id: str
    endpoint_name: str
    endpoint_url: str
    provider_hint: str | None
    phases: list[PhaseResult]
    stub_entry: dict[str, Any]
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "endpoint_name": self.endpoint_name,
            "endpoint_url": self.endpoint_url,
            "provider_hint": self.provider_hint,
            "phases": [
                {"name": p.name, "status": p.status, "details": p.details, "data": p.data}
                for p in self.phases
            ],
            "stub_entry": self.stub_entry,
            "notes": self.notes,
        }


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_PROBE_TIMEOUT_S: float = 30.0
MIN_PROBE_TIMEOUT_S: float = 0.5
PROBE_PROMPT: str = "Reply with one word: ok"
PROBE_MAX_TOKENS: int = 50

# Rough, best-effort URLs per provider. We never claim these are exhaustive
# — they're fallback diagnostics only, included so an operator who sees
# Phase E == UNKNOWN has a place to start.
PROVIDER_PRICING_URLS: dict[str, str] = {
    "openai": "https://openai.com/api/pricing/",
    "azure-openai-responses": "https://azure.microsoft.com/en-us/pricing/details/cognitive-services/openai-service/",
    "anthropic": "https://docs.anthropic.com/en/docs/about-claude/pricing",
    "google": "https://ai.google.dev/pricing",
    "xai": "https://docs.x.ai/docs/models",
    "minimax": "https://platform.minimax.io/docs/pricing/overview",
    "zai": "https://z.ai/pricing",
    "kimi-code": "https://kimi.com/pricing",
    "pioneer": "https://pioneer.ai/pricing",
    "ollama": "https://ollama.com/library",
    "omlx": "",
    "vmlx": "",
    "rapid-mlx": "",
    "rapid-mlx-qwen36": "",
}


# ---------------------------------------------------------------------------
# HTTP helpers — small, no new deps
# ---------------------------------------------------------------------------

def _set_socket_timeout(timeout: float) -> None:
    """Best-effort global socket timeout so DNS / connect don't hang.

    ``urllib`` only honours ``timeout`` on the open call, but DNS resolution
    on macOS can still stall behind a captive portal. We set a soft global
    default so probe hangs self-heal within ``timeout`` even when the upstream
    accepts the TCP connection but never returns.
    """
    try:
        socket.setdefaulttimeout(max(MIN_PROBE_TIMEOUT_S, float(timeout)))
    except Exception:  # noqa: BLE001 — defensive, must not break callers
        pass


def _post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
) -> tuple[int | None, dict[str, Any] | None, str | None]:
    """POST ``payload`` and return ``(status, body, error_class)``.

    ``error_class`` is a short human-readable tag such as ``"TIMEOUT"``,
    ``"REJECTED_400"``, ``"CONNECTION_REFUSED"``, ``"INVALID_JSON"`` etc.
    It's never empty on failure; on success, it is ``None``.
    """
    _set_socket_timeout(timeout)
    body = json.dumps(payload).encode("utf-8")
    req_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "citadel-onboard/0.1",
        **headers,
    }
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status = int(r.status)
            raw = r.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", "ignore")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
        return exc.code, _maybe_json(raw), f"REJECTED_{exc.code}"
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        if isinstance(reason, socket.timeout):
            return None, None, "TIMEOUT"
        return None, None, f"URL_ERROR:{type(reason).__name__ if reason else 'URLError'}"
    except socket.timeout:
        return None, None, "TIMEOUT"
    except ConnectionRefusedError:
        return None, None, "CONNECTION_REFUSED"
    except ConnectionResetError:
        return None, None, "CONNECTION_RESET"
    except OSError as exc:
        return None, None, f"OS_ERROR:{exc.errno or type(exc).__name__}"
    except Exception as exc:  # noqa: BLE001 — diagnostic surface for operator
        return None, None, f"{type(exc).__name__}"
    finally:
        # Restore the previous default so other parts of the process are not
        # affected by our temporary tightening.
        _set_socket_timeout(0)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    parsed = _maybe_json(raw)
    if parsed is None and status is not None and 200 <= status < 300:
        # Body that wasn't JSON — wrap so callers can still inspect.
        return status, {"raw_body": raw[:1000], "elapsed_ms": elapsed_ms}, None
    if parsed is not None:
        parsed.setdefault("_elapsed_ms", elapsed_ms)
    return status, parsed, None


def _get_json(url: str, headers: dict[str, str], timeout: float) -> tuple[int | None, dict[str, Any] | None, str | None]:
    _set_socket_timeout(timeout)
    req_headers = {"Accept": "application/json", "User-Agent": "citadel-onboard/0.1", **headers}
    req = urllib.request.Request(url, headers=req_headers)
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status = int(r.status)
            raw = r.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", "ignore")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
        return exc.code, _maybe_json(raw), f"REJECTED_{exc.code}"
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        if isinstance(reason, socket.timeout):
            return None, None, "TIMEOUT"
        return None, None, f"URL_ERROR:{type(reason).__name__ if reason else 'URLError'}"
    except socket.timeout:
        return None, None, "TIMEOUT"
    except ConnectionRefusedError:
        return None, None, "CONNECTION_REFUSED"
    except OSError as exc:
        return None, None, f"OS_ERROR:{exc.errno or type(exc).__name__}"
    except Exception as exc:  # noqa: BLE001
        return None, None, f"{type(exc).__name__}"
    finally:
        _set_socket_timeout(0)
    parsed = _maybe_json(raw)
    if parsed is None and status is not None and 200 <= status < 300:
        return status, {"raw_body": raw[:1000]}, None
    return status, parsed, None


def _maybe_json(raw: str) -> dict[str, Any] | None:
    if not raw:
        return None
    s = raw.strip()
    if not s or s[0] not in "{[":
        return None
    try:
        parsed = json.loads(s)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


# ---------------------------------------------------------------------------
# Endpoint resolution — figure out which EndpointConfig the model id lives on
# ---------------------------------------------------------------------------

def resolve_endpoint(
    cfg: LMOConfig,
    model_id: str,
    *,
    override_url: str | None = None,
    provider_hint: str | None = None,
) -> EndpointConfig:
    """Pick an endpoint to probe.

    Precedence:

    1. ``override_url`` — synthesise a minimal :class:`EndpointConfig`.
    2. ``provider_hint`` — match against ``endpoint.name``.
    3. Any endpoint whose ``static_models`` contains ``model_id``.
    4. Any endpoint whose ``name/<model_id>`` appears in ``cfg.policies``.
    5. Fall back to the first enabled endpoint whose kind is ``openai``.

    Raises ``OnboardEndpointError`` if nothing matches and there is no
    override URL.
    """
    if override_url:
        return EndpointConfig(
            name=provider_hint or "onboard-override",
            base_url=override_url,
            kind="openai",
            enabled=True,
            requires_auth=False,
            auth_header=False,
        )

    candidates: list[EndpointConfig] = list(cfg.endpoints)
    if provider_hint:
        named = [e for e in candidates if e.name == provider_hint]
        if named:
            return named[0]
        raise OnboardEndpointError(
            f"provider_hint={provider_hint!r} did not match any configured endpoint (known: "
            + ", ".join(sorted({e.name for e in candidates}))
            + ")"
        )
    bare_matches = [e for e in candidates if model_id in set(e.static_models or [])]
    if bare_matches:
        return bare_matches[0]
    alias_matches = [e for e in candidates if f"{e.name}/{model_id}" in cfg.policies]
    if alias_matches:
        return alias_matches[0]
    fallback = [e for e in candidates if e.kind == "openai" and e.enabled]
    if fallback:
        return fallback[0]
    raise OnboardEndpointError(
        "no endpoint matched the requested model_id and no --endpoint / --provider was given"
    )


# ---------------------------------------------------------------------------
# Probe phases
# ---------------------------------------------------------------------------

def _phase_a_reachability(
    endpoint: EndpointConfig, model_id: str, *, timeout: float
) -> PhaseResult:
    started = time.monotonic()
    url = _models_url(endpoint)
    status, body, err = _get_json(url, _safe_headers(endpoint), timeout)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    details: list[str] = [f"GET {url}"]
    raw: dict[str, Any] = {}
    matched_upstream_id: str | None = None
    if err is not None or body is None:
        details.append(f"- failed ({err or 'no_body'}) in {elapsed_ms} ms")
        return PhaseResult(
            name="reachability",
            status="unreachable",
            details=details,
            data={"elapsed_ms": elapsed_ms, "error": err, "requested_id": model_id, "upstream_id": None},
        )
    details.append(f"- ok (response time {elapsed_ms} ms, status={status})")
    data_payload = body.get("data", []) if isinstance(body.get("data"), list) else []
    candidates = [model_id]
    # Allow users to pass a namespaced id and have us find the bare deployment name.
    if "/" in model_id:
        candidates.append(model_id.split("/", 1)[1])
    matched_item: dict[str, Any] | None = None
    matched_via: str | None = None
    for variant in candidates:
        found = next(
            (item for item in data_payload if isinstance(item, dict) and item.get("id") == variant),
            None,
        )
        if found:
            matched_item = found
            matched_via = "exact"
            matched_upstream_id = variant
            break
    # Fall back to prefix match (e.g. operator passes `gpt-5.5`, upstream has `gpt-5.5-2026-04-24`).
    # We only treat it as a hit if it starts with `model_id` AND followed by a non-letter char,
    # so that `gpt-5.4` doesn't match `gpt-5.4-pro`.
    if matched_item is None:
        for item in data_payload:
            if not isinstance(item, dict):
                continue
            upstream_id = str(item.get("id") or "")
            if not upstream_id:
                continue
            if upstream_id == model_id:
                matched_item = item
                matched_upstream_id = upstream_id
                matched_via = "exact"
                break
            if upstream_id.startswith(model_id) and len(upstream_id) > len(model_id) and not upstream_id[len(model_id)].isalpha():
                matched_item = item
                matched_upstream_id = upstream_id
                matched_via = "prefix"
                break
    if matched_item is not None:
        # Keep the full upstream model item: phases C (window) and E
        # (pricing) mine it for contextWindow/maxTokens/pricing metadata.
        raw = dict(matched_item)
        raw["created"] = matched_item.get("created") or matched_item.get("created_at")
        raw["owned_by"] = matched_item.get("owned_by") or matched_item.get("ownedBy")
        if matched_via == "prefix":
            details.append(
                f"- model id matched via prefix: requested={model_id!r} -> upstream={raw['id']!r}"
            )
        else:
            details.append(
                f"- model id seen in upstream `/v1/models` (id={raw['id']!r}, owned_by={raw.get('owned_by')!r})"
            )
    else:
        details.append(
            f"- WARNING: model id {model_id!r} not found in upstream `/v1/models` payload "
            f"({len(data_payload)} models reported)"
        )
    status_label = "ok" if matched_item is not None else "partial"
    return PhaseResult(
        name="reachability",
        status=status_label,
        details=details,
        data={
            "elapsed_ms": elapsed_ms,
            "status": status,
            "raw": raw,
            "matched_via": matched_via,
            "requested_id": model_id,
            "upstream_id": matched_upstream_id,
            "model_payload_count": len(data_payload),
        },
    )


def _probe_shape(
    endpoint: EndpointConfig,
    *,
    label: str,
    url: str,
    payload: dict[str, Any],
    success_predicate,
    timeout: float,
) -> PhaseResult:
    """Issue one minimal probe POST and return a classified outcome.

    ``payload`` must already include any required prompt and max_tokens.
    ``url`` is the absolute URL to POST against — pass one of the helpers
    (``_responses_url``, ``_messages_url``, ``_chat_completions_url``)
    so the URL is built consistently. ``success_predicate`` receives
    ``(status, parsed_body)`` and returns ``True`` if the response
    counts as ``SUPPORTED``. Anything else is treated as evidence of
    non-support (with the raw error message preserved when available)
    — never silently flattened to "unknown".
    """
    status, body, err = _post_json(url, payload, _safe_headers(endpoint), timeout)
    details: list[str] = []
    if err is not None:
        details.append(f"- {label}: {err}")
        return PhaseResult(
            name="reasoning_dial",
            status="partial" if err in ("TIMEOUT", "CONNECTION_REFUSED", "CONNECTION_RESET") else "ok",
            details=details,
            data={"shape": label, "outcome": err},
        )
    assert body is not None and status is not None
    passed = success_predicate(status, body)
    if passed:
        details.append(f"- {label}: SUPPORTED (returned {status} with content)")
        return PhaseResult(
            name="reasoning_dial",
            status="ok",
            details=details,
            data={"shape": label, "outcome": "SUPPORTED", "status": status},
        )
    err_msg = _extract_error_message(body) or "rejected by upstream"
    details.append(f"- {label}: NOT_SUPPORTED ({status}: {err_msg})")
    return PhaseResult(
        name="reasoning_dial",
        status="ok",
        details=details,
        data={"shape": label, "outcome": "NOT_SUPPORTED", "status": status, "error": err_msg},
    )


def _phase_b_reasoning(endpoint: EndpointConfig, model_id: str, *, timeout: float) -> PhaseResult:
    """Probe each known upstream reasoning shape; aggregate outcomes.

    A probe is ``SUPPORTED`` iff the upstream returns 2xx AND the body
    carries real content (non-empty ``output_text`` / ``text`` /
    ``content[].text`` / ``message.content``). An upstream that returns
    200 with an empty payload does NOT count — that's almost always a
    driver dropping the reasoning knob, not a real success.
    """
    prompt_message = [{"role": "user", "content": PROBE_PROMPT}]

    def _ok_text(parsed: dict[str, Any], *paths: str) -> bool:
        for path in paths:
            value = _pluck(parsed, path)
            if isinstance(value, str) and value.strip():
                return True
            if isinstance(value, list) and value:
                if any(isinstance(item, str) and item.strip() for item in value):
                    return True
        return False

    # 1) OpenAI Responses — POST /v1/responses  with reasoning.effort
    openai_responses = _probe_shape(
        endpoint,
        label="openai_responses_reasoning",
        url=_responses_url(endpoint),
        payload={
            "model": model_id,
            "input": PROBE_PROMPT,
            "reasoning": {"effort": "high"},
            "max_output_tokens": PROBE_MAX_TOKENS,
        },
        success_predicate=lambda s, b: 200 <= s < 300 and _ok_text(b, "output_text", "output[].content[].text"),
        timeout=timeout,
    )

    # 2) Anthropic Messages — POST /v1/messages with thinking + output_config
    anthropic_messages = _probe_shape(
        endpoint,
        label="anthropic_adaptive_thinking",
        url=_messages_url(endpoint),
        payload={
            "model": model_id,
            "max_tokens": PROBE_MAX_TOKENS,
            "messages": prompt_message,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "high"},
        },
        success_predicate=lambda s, b: 200 <= s < 300 and _ok_text(
            b, "content[0].text", "content[].text", "content.text"
        ),
        timeout=timeout,
    )

    # 3) Gemini thinkingConfig — POST /v1beta/models/{model}:generateContent?key=...
    gemini_thinking = _probe_shape(
        endpoint,
        label="gemini_thinking_config",
        url=_gemini_generate_url(endpoint, model_id),
        payload={
            "contents": [{"parts": [{"text": PROBE_PROMPT}]}],
            "generationConfig": {
                "thinkingConfig": {"thinkingBudget": 1024},
                "maxOutputTokens": PROBE_MAX_TOKENS,
            },
        },
        success_predicate=lambda s, b: 200 <= s < 300 and _ok_text(
            b, "candidates[0].content.parts[0].text", "candidates[].content.parts[].text"
        ),
        timeout=timeout,
    )

    # 4) Plain OpenAI chat-completions reasoning_effort — POST /v1/chat/completions
    chat_completions = _probe_shape(
        endpoint,
        label="openai_chat_reasoning_effort",
        url=_chat_completions_url(endpoint),
        payload={
            "model": model_id,
            "messages": prompt_message,
            "max_tokens": PROBE_MAX_TOKENS,
            "reasoning_effort": "high",
        },
        success_predicate=lambda s, b: 200 <= s < 300 and _ok_text(b, "choices[0].message.content"),
        timeout=timeout,
    )

    # 5) xAI thought_level — same /chat/completions surface, different field
    xai_thought = _probe_shape(
        endpoint,
        label="xai_thought_level",
        url=_chat_completions_url(endpoint),
        payload={
            "model": model_id,
            "messages": prompt_message,
            "max_tokens": PROBE_MAX_TOKENS,
            "thought_level": "high",
        },
        success_predicate=lambda s, b: 200 <= s < 300 and _ok_text(b, "choices[0].message.content"),
        timeout=timeout,
    )

    supported = []
    rejected: list[tuple[str, str]] = []
    timed_out: list[str] = []
    for phase in (openai_responses, anthropic_messages, gemini_thinking, chat_completions, xai_thought):
        outcome = phase.data.get("outcome")
        shape = phase.data.get("shape", "")
        if outcome == "SUPPORTED":
            supported.append(shape)
        elif outcome == "NOT_SUPPORTED":
            rejected.append((shape, phase.data.get("error") or phase.data.get("outcome", "")))
        elif outcome in ("TIMEOUT", "URL_ERROR:TimeoutError", "CONNECTION_REFUSED", "CONNECTION_RESET"):
            timed_out.append(shape)
        # URL_ERROR / OS_ERROR counted as a transient miss, not "unknown"

    status = "ok" if supported else ("partial" if rejected or timed_out else "skipped")
    details = (
        [f"- OpenAI Responses reasoning: {_fmt_outcome(openai_responses.data)}"]
        + [f"- Anthropic adaptive thinking: {_fmt_outcome(anthropic_messages.data)}"]
        + [f"- Gemini thinkingConfig: {_fmt_outcome(gemini_thinking.data)}"]
        + [f"- OpenAI chat-completions reasoning_effort: {_fmt_outcome(chat_completions.data)}"]
        + [f"- xAI thought_level: {_fmt_outcome(xai_thought.data)}"]
    )
    return PhaseResult(
        name="reasoning_dial",
        status=status,
        details=details,
        data={
            "supported": supported,
            "rejected": rejected,
            "timed_out": timed_out,
        },
    )


def _fmt_outcome(phase_data: dict[str, Any]) -> str:
    outcome = phase_data.get("outcome", "UNKNOWN")
    if outcome == "SUPPORTED":
        return f"SUPPORTED ({phase_data.get('status')})"
    if outcome == "NOT_SUPPORTED":
        err = phase_data.get("error") or "rejected"
        return f"NOT_SUPPORTED ({phase_data.get('status')}: {err})"
    return outcome


def _phase_c_window(
    endpoint: EndpointConfig,
    model_id: str,
    reachability_data: dict[str, Any],
    *,
    timeout: float,
) -> PhaseResult:
    """Read context_window + max_output_tokens from the upstream payload.

    If the upstream `/v1/models` body didn't already carry those fields,
    we fall back to a minimal shape-probe to see what default the vendor
    driver is willing to accept.
    """
    raw = reachability_data.get("raw", {}) if isinstance(reachability_data, dict) else {}
    if not isinstance(raw, dict):
        raw = {}
    context_window = _pluck_int(raw, "context_window", "contextWindow", "context_length", "max_input_tokens")
    max_output = _pluck_int(raw, "max_output_tokens", "maxTokens", "max_tokens_limit", "maxOutputTokens")
    source_context = "upstream" if context_window else "unknown"
    source_max = "upstream" if max_output else "unknown"

    # The reachability payload is the /v1/models response, not per-model; a
    # second probe via chat/completions with a large max_tokens tells us the
    # vendor-default cap when the metadata didn't expose it.
    if context_window is None or max_output is None:
        payload = {
            "model": model_id,
            "messages": [{"role": "user", "content": PROBE_PROMPT}],
            "max_tokens": max(PROBE_MAX_TOKENS, 64),
        }
        status, body, _ = _post_json(
            _chat_completions_url(endpoint),
            payload,
            _safe_headers(endpoint),
            timeout,
        )
        if isinstance(body, dict):
            model_payload = body.get("model") if isinstance(body.get("model"), dict) else None
            if isinstance(model_payload, dict):
                if context_window is None:
                    val = _pluck_int(model_payload, "context_window")
                    if val:
                        context_window = val
                        source_context = "upstream_runtime"
                if max_output is None:
                    val = _pluck_int(model_payload, "max_tokens_limit") or _pluck_int(model_payload, "max_output_tokens")
                    if val:
                        max_output = val
                        source_max = "upstream_runtime"

    details: list[str] = []
    if context_window:
        details.append(f"- Context window: {context_window} ({source_context})")
    else:
        details.append("- Context window: unknown")
    if max_output:
        details.append(f"- Max output tokens: {max_output} ({source_max})")
    else:
        details.append("- Max output tokens: unknown")
    if context_window is None and max_output is None:
        details.append("- Recommend conservative default: 32768 / 4096")

    return PhaseResult(
        name="window",
        status="ok" if context_window or max_output else "skipped",
        details=details,
        data={
            "context_window": context_window,
            "max_output_tokens": max_output,
            "source_context": source_context,
            "source_max_output": source_max,
        },
    )


def _phase_d_modalities(endpoint: EndpointConfig, model_id: str, *, timeout: float) -> PhaseResult:
    """Probe modal-level capabilities.

    A capability is ``supported`` iff the upstream returns 2xx with a
    payload that we can interpret. We probe **text** by reusing the
    chat-completions shape and treating rejection (400 / 422 / 404) as
    ``not supported``. Image / audio / file / structured-output probes
    follow the same pattern but fall back to ``unknown`` when an
    upstream accepts the request and returns 200 but its body doesn't
    actually contain modality hints (most vendors do that — the JSON
    payload is identical regardless of which modalities are exposed).
    """
    text_supported, text_detail = _probe_modality_text(endpoint, model_id, timeout)
    image_in, image_in_detail = _probe_modality_image(endpoint, model_id, timeout)
    structured, structured_detail = _probe_modality_structured(endpoint, model_id, timeout)
    tool_calls, tool_calls_detail = _probe_modality_tools(endpoint, model_id, timeout)

    details = [
        f"- Text in: {text_detail}",
        f"- Image in: {image_in_detail}",
        f"- Tool calls: {tool_calls_detail}",
        f"- Structured output: {structured_detail}",
        "- Audio in: unknown (not probed)",
        "- File in: unknown (not probed)",
        "- Image out: unknown (not probed)",
        "- Audio out: unknown (not probed)",
    ]
    return PhaseResult(
        name="modalities",
        status="partial",
        details=details,
        data={
            "text_in": text_supported,
            "image_in": image_in,
            "structured_output": structured,
            "tool_calls": tool_calls,
            "audio_in": "unknown",
            "file_in": "unknown",
            "image_out": "unknown",
            "audio_out": "unknown",
        },
    )


def _phase_e_pricing(
    endpoint: EndpointConfig,
    reachability_data: dict[str, Any],
    model_metadata: dict[str, Any],
) -> PhaseResult:
    """Read pricing from upstream if exposed; otherwise link to vendor."""
    pricing = None
    source = "unknown"
    raw_item = reachability_data.get("raw") if isinstance(reachability_data, dict) else None
    for payload in (
        reachability_data if isinstance(reachability_data, dict) else {},
        raw_item if isinstance(raw_item, dict) else {},
        model_metadata,
    ):
        if not isinstance(payload, dict):
            continue
        candidate = payload.get("pricing")
        if isinstance(candidate, dict) and (candidate.get("prompt") or candidate.get("completion")):
            pricing = candidate
            source = "upstream"
            break
        for key in ("pricing", "prices"):
            val = payload.get(key)
            if isinstance(val, dict) and (val.get("prompt") or val.get("completion")):
                pricing = val
                source = "upstream"
                break
        if pricing:
            break

    input_price = None
    output_price = None
    if isinstance(pricing, dict):
        input_price = _pluck_float(pricing, "prompt", "input", "input_price")
        output_price = _pluck_float(pricing, "completion", "output", "output_price")

    details: list[str] = []
    if input_price is not None:
        details.append(f"- Input $/Mtok: {input_price} ({source})")
    else:
        details.append("- Input $/Mtok: unknown")
    if output_price is not None:
        details.append(f"- Output $/Mtok: {output_price} ({source})")
    else:
        details.append("- Output $/Mtok: unknown")

    fallback_url = PROVIDER_PRICING_URLS.get(endpoint.name, "")
    if not pricing and fallback_url:
        details.append(f"- See vendor pricing: {fallback_url}")

    return PhaseResult(
        name="pricing",
        status="ok" if pricing else "skipped",
        details=details,
        data={
            "pricing": pricing,
            "input_per_mtok": input_price,
            "output_per_mtok": output_price,
            "source": source,
            "vendor_pricing_url": fallback_url or None,
        },
    )


# ---------------------------------------------------------------------------
# Modality probe helpers
# ---------------------------------------------------------------------------

def _probe_modality_text(endpoint: EndpointConfig, model_id: str, timeout: float) -> tuple[str, str]:
    payload = {
        "model": model_id,
        "messages": [{"role": "user", "content": PROBE_PROMPT}],
        "max_tokens": PROBE_MAX_TOKENS,
    }
    status, body, err = _post_json(_chat_completions_url(endpoint), payload, _safe_headers(endpoint), timeout)
    if err in ("TIMEOUT", "URL_ERROR:TimeoutError", "CONNECTION_REFUSED", "CONNECTION_RESET"):
        return "unknown", f"unknown (probe {err})"
    if status is None or status >= 400:
        return "not supported", f"not supported ({status or err})"
    if isinstance(body, dict) and _pluck_text(body, "choices[0].message.content"):
        return "supported", "supported"
    return "unknown", "unknown (no content field)"


def _probe_modality_image(endpoint: EndpointConfig, model_id: str, timeout: float) -> tuple[str, str]:
    payload = {
        "model": model_id,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": PROBE_PROMPT},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABAQAAAAA="}},
                ],
            }
        ],
        "max_tokens": PROBE_MAX_TOKENS,
    }
    status, body, err = _post_json(_chat_completions_url(endpoint), payload, _safe_headers(endpoint), timeout)
    if err in ("TIMEOUT", "URL_ERROR:TimeoutError", "CONNECTION_REFUSED", "CONNECTION_RESET"):
        return "unknown", f"unknown (probe {err})"
    if status and 400 <= status < 500:
        return "not supported", f"not supported ({status}: {_extract_error_message(body) or 'rejected'})"
    if status and 200 <= status < 300:
        return "supported", "supported (accepted image input)"
    return "unknown", "unknown"


def _probe_modality_structured(endpoint: EndpointConfig, model_id: str, timeout: float) -> tuple[str, str]:
    payload = {
        "model": model_id,
        "messages": [{"role": "user", "content": "Respond with JSON: {\"ok\": true}"}],
        "max_tokens": PROBE_MAX_TOKENS,
        "response_format": {"type": "json_object"},
    }
    status, body, err = _post_json(_chat_completions_url(endpoint), payload, _safe_headers(endpoint), timeout)
    if err in ("TIMEOUT", "URL_ERROR:TimeoutError", "CONNECTION_REFUSED", "CONNECTION_RESET"):
        return "unknown", f"unknown (probe {err})"
    if status and 400 <= status < 500:
        return "not supported", f"not supported ({status}: {_extract_error_message(body) or 'rejected'})"
    if status and 200 <= status < 300:
        return "supported", "supported (response_format accepted)"
    return "unknown", "unknown"


def _probe_modality_tools(endpoint: EndpointConfig, model_id: str, timeout: float) -> tuple[str, str]:
    payload = {
        "model": model_id,
        "messages": [{"role": "user", "content": PROBE_PROMPT}],
        "max_tokens": PROBE_MAX_TOKENS,
        "tools": [{"type": "function", "function": {"name": "noop", "description": "noop", "parameters": {"type": "object", "properties": {}}}}],
    }
    status, body, err = _post_json(_chat_completions_url(endpoint), payload, _safe_headers(endpoint), timeout)
    if err in ("TIMEOUT", "URL_ERROR:TimeoutError", "CONNECTION_REFUSED", "CONNECTION_RESET"):
        return "unknown", f"unknown (probe {err})"
    if status and 400 <= status < 500:
        return "not supported", f"not supported ({status}: {_extract_error_message(body) or 'rejected'})"
    if status and 200 <= status < 300:
        return "supported", "supported (tool definition accepted)"
    return "unknown", "unknown"


# ---------------------------------------------------------------------------
# URL & header helpers
# ---------------------------------------------------------------------------

def _safe_headers(endpoint: EndpointConfig) -> dict[str, str]:
    """Resolve auth headers defensively. If auth resolution fails, fall back to the static headers."""
    try:
        return auth_headers(endpoint)
    except Exception:  # noqa: BLE001 — never let an auth hiccup kill a probe
        return dict(endpoint.headers or {})


def _models_url(endpoint: EndpointConfig) -> str:
    """Resolve a sensible ``/models`` URL for the given endpoint.

    Endpoint URLs come in three shapes:

    * ``https://api.example.com/v1``  → ``https://api.example.com/v1/models``
    * ``https://api.example.com``      → ``https://api.example.com/v1/models``
    * ``https://generativelanguage.googleapis.com/v1beta``
      → ``https://generativelanguage.googleapis.com/v1beta/models``

    We distinguish OpenAI-style (``/v1`` suffix) from everything else;
    for non-OpenAI style endpoints we trust the configured base.
    """
    base = endpoint.base_url.rstrip("/")
    if base.endswith("/v1"):
        # Citadel-style: the ``/v1`` is part of the OpenAI version path.
        return base + "/models"
    if base.endswith("/v1beta"):
        # Google Generative AI: the ``/v1beta`` is the api-base tag.
        return base + "/models"
    # Bare host: assume the OpenAI convention and append ``/v1/models``.
    return base + "/v1/models"


def _chat_completions_url(endpoint: EndpointConfig) -> str:
    base = endpoint.base_url.rstrip("/")
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def _responses_url(endpoint: EndpointConfig) -> str:
    base = endpoint.base_url.rstrip("/")
    if base.endswith("/v1"):
        return base + "/responses"
    return base + "/v1/responses"


def _messages_url(endpoint: EndpointConfig) -> str:
    base = endpoint.base_url.rstrip("/")
    if base.endswith("/v1"):
        return base + "/messages"
    return base + "/v1/messages"


def _gemini_generate_url(endpoint: EndpointConfig, model_id: str) -> str:
    """Resolve a Google Generative-AI ``:generateContent`` URL.

    The endpoint config's ``base_url`` is normally
    ``https://generativelanguage.googleapis.com/v1beta``; we append
    ``/models/<model>:generateContent`` to that. The API key travels via
    ``?key=`` query param (Google's headers-deliver auth is configured
    separately by the operator).
    """
    base = endpoint.base_url.rstrip("/")
    # Strip a trailing ``/v1beta`` or ``/v1`` if present so we can compose
    # the canonical Gemini path. We DON'T rewrite ``/v1beta`` away if it's
    # not at the very end (Citadel config keeps it as the api-base tag).
    if base.endswith("/v1"):
        base = base[:-3]
    return f"{base}/models/{model_id}:generateContent"


def _extract_error_message(body: dict[str, Any] | None) -> str | None:
    """Best-effort extraction of an upstream error message."""
    if not isinstance(body, dict):
        return None
    err = body.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or err.get("msg") or err.get("detail")
        if isinstance(msg, str):
            return msg[:200]
    detail = body.get("detail")
    if isinstance(detail, str):
        return detail[:200]
    return None


def _pluck(payload: Any, dotted: str) -> Any:
    """Return ``payload`` followed by ``dotted`` indices, or ``None``."""
    cur: Any = payload
    for key in dotted.split("."):
        if "[" in key:
            name, _, idx = key.partition("[")
            idx = idx.rstrip("]")
            try:
                idx_i = int(idx)
            except ValueError:
                return None
            if isinstance(cur, dict) and name:
                cur = cur.get(name)
            if isinstance(cur, list) and 0 <= idx_i < len(cur):
                cur = cur[idx_i]
            else:
                return None
        else:
            if isinstance(cur, dict):
                cur = cur.get(key)
            else:
                return None
    return cur


def _pluck_text(payload: dict[str, Any], dotted: str) -> str | None:
    val = _pluck(payload, dotted)
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None


def _pluck_int(payload: dict[str, Any], *keys: str) -> int | None:
    for key in keys:
        v = payload.get(key) if isinstance(payload, dict) else None
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return int(v)
        if isinstance(v, str):
            try:
                return int(v)
            except ValueError:
                continue
    return None


def _pluck_float(payload: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        v = payload.get(key) if isinstance(payload, dict) else None
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
        if isinstance(v, str):
            try:
                return float(v)
            except ValueError:
                continue
    return None


# ---------------------------------------------------------------------------
# Stub synthesis — what to actually write to the config
# ---------------------------------------------------------------------------

def _synthesise_stub(
    model_id: str,
    endpoint: EndpointConfig,
    phases: list[PhaseResult],
) -> dict[str, Any]:
    """Synthesise a policy-shaped stub entry from probe results.

    The shape mirrors what's already in ``config/enterprise.example.json``
    under ``policies``: a ``Policy`` instance with the fields actually
    observed plus a small ``meta`` block with phase provenance.
    """
    by_name = {p.name: p for p in phases}
    window = by_name.get("window")
    pricing = by_name.get("pricing")
    reasoning = by_name.get("reasoning_dial")
    modalities = by_name.get("modalities")

    context_window = (window.data.get("context_window") if isinstance(window, PhaseResult) else None) or 32768
    max_output = (window.data.get("max_output_tokens") if isinstance(window, PhaseResult) else None) or 4096

    # Pick a recommended reasoning effort only if the openai_responses shape
    # (or any other shape) explicitly succeeded. Otherwise leave it null so a
    # future operator can wire it.
    if isinstance(reasoning, PhaseResult) and reasoning.data.get("supported"):
        reasoning_effort = "high"
    else:
        reasoning_effort = None

    # Defaults tuneable for a single-policy file; copied from the existing
    # schema in ``lmo/config.py`` so a synthesised stub never drifts from
    # what Citadel will actually load.
    stub = {
        "context_window": context_window,
        "max_output_tokens": max_output,
        "default_max_tokens": min(max_output, 4096),
        "warmup_prompt": "Return OK",
        "health_timeout_seconds": 30,
        "warmup_timeout_seconds": 120,
        "load_timeout_seconds": 120,
        "unload_timeout_seconds": 120,
        # Omit concurrency so the configured default is inherited.
        "min_reasoning_max_tokens": {},
        "benchmark_eligible": False,
        "expose_to_openclaw": False,
        "load_command": [],
        "unload_command": [],
    }
    if reasoning_effort:
        stub["min_reasoning_max_tokens"] = {
            _highest_supported_reasoning(reasoning or PhaseResult("reasoning_dial", "skipped")): max_output
        }
    meta = {
        "model_id": model_id,
        "endpoint": endpoint.name,
        "endpoint_base_url": endpoint.base_url,
        "endpoint_kind": endpoint.kind,
        "synthesised_by": "citadel model onboard",
        "phase_summary": {
            "A_reachability": by_name.get("reachability").status if by_name.get("reachability") else "skipped",
            "B_reasoning": reasoning.status if reasoning else "skipped",
            "C_window": window.status if window else "skipped",
            "D_modalities": modalities.status if modalities else "skipped",
            "E_pricing": pricing.status if pricing else "skipped",
        },
        "recommended_reasoning_dials": (
            reasoning.data.get("supported", []) if isinstance(reasoning, PhaseResult) else []
        ),
        "vendor_pricing_url": (
            pricing.data.get("vendor_pricing_url") if isinstance(pricing, PhaseResult) else None
        ),
    }
    return {"policies": {f"{endpoint.name}/{model_id}": stub}, "_meta": meta}


def _highest_supported_reasoning(reasoning: PhaseResult) -> str:
    preferred = (
        "xai_thought_level",
        "openai_responses_reasoning",
        "anthropic_adaptive_thinking",
        "openai_chat_reasoning_effort",
        "gemini_thinking_config",
    )
    supported = set(reasoning.data.get("supported", []))
    for shape in preferred:
        if shape in supported:
            return shape
    return "high"


# ---------------------------------------------------------------------------
# Apply path — atomic write, backup, timestamped
# ---------------------------------------------------------------------------

class OnboardEndpointError(RuntimeError):
    """Raised when no endpoint can be resolved for the requested model."""


def apply_stub(
    *,
    config_path: str | os.PathLike[str] | None,
    stub: dict[str, Any],
) -> dict[str, Any]:
    """Write the stub to disk atomically and return a receipt.

    The stub is merged under ``policies`` and a model_aliases entry is
    added if missing. Returns ``{"applied": bool, "backup_path": str|None,
    "config_path": str|None, "error": str|None}``.
    """
    if not config_path:
        return {"applied": False, "backup_path": None, "config_path": None, "error": "no_config_path"}
    cfg_file = Path(config_path).expanduser()
    if not cfg_file.exists():
        return {"applied": False, "backup_path": None, "config_path": str(cfg_file), "error": "config_not_found"}
    try:
        original = json.loads(cfg_file.read_text())
    except Exception as exc:  # noqa: BLE001 — operator-receipt diagnostics
        return {"applied": False, "backup_path": None, "config_path": str(cfg_file),
                "error": f"config_unreadable:{type(exc).__name__}: {exc}"}

    # Fable 5 hardening (2026-06-17): keep the on-disk schema faithful.
    # We only merge into ``policies`` and never overwrite an existing entry
    # unless keys match exactly — so a re-run of ``onboard`` doesn't stomp
    # an operator's prior tuning.
    merged = dict(original)
    merged.setdefault("policies", {})
    policies_out = dict(merged["policies"])
    meta_entries = {k: v for k, v in stub.items() if k.startswith("_")}
    # _synthesise_stub returns {"policies": {"<endpoint>/<model>": {...}}, "_meta": ...}
    # — unwrap the envelope so entries merge into the config's top-level
    # ``policies`` map instead of nesting under policies.policies.
    nested = stub.get("policies")
    if isinstance(nested, dict):
        policy_blocks = nested
    else:
        policy_blocks = {k: v for k, v in stub.items() if not k.startswith("_")}
    for policy_name, policy_body in policy_blocks.items():
        existing = policies_out.get(policy_name, {})
        if isinstance(existing, dict):
            merged_block = dict(existing)
            for key, value in policy_body.items():
                merged_block.setdefault(key, value)
            policies_out[policy_name] = merged_block
        else:
            policies_out[policy_name] = policy_body
    merged["policies"] = policies_out

    if isinstance(meta_entries.get("_meta"), dict) and "model_id" in meta_entries["_meta"]:
        merged.setdefault("_onboard_meta", [])
        merged["_onboard_meta"] = [
            *merged["_onboard_meta"],
            meta_entries["_meta"],
        ]

    backup = cfg_file.with_name(f"{cfg_file.name}.bak-{int(time.time())}")
    try:
        shutil.copy2(cfg_file, backup)
    except Exception as exc:  # noqa: BLE001
        return {"applied": False, "backup_path": None, "config_path": str(cfg_file),
                "error": f"backup_failed:{type(exc).__name__}: {exc}"}

    tmp_path = cfg_file.with_name(f".{cfg_file.name}.onboard-tmp-{os.getpid()}")
    try:
        rendered = json.dumps(merged, indent=2, sort_keys=False).encode("utf-8") + b"\n"
        with open(tmp_path, "wb") as f:
            f.write(rendered)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_path, cfg_file)
    except Exception as exc:  # noqa: BLE001
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        return {"applied": False, "backup_path": str(backup), "config_path": str(cfg_file),
                "error": f"write_failed:{type(exc).__name__}: {exc}"}
    return {"applied": True, "backup_path": str(backup), "config_path": str(cfg_file), "error": None}


# ---------------------------------------------------------------------------
# Top-level orchestrator
# ---------------------------------------------------------------------------

def run_onboard(
    cfg: LMOConfig,
    model_id: str,
    *,
    endpoint_override: str | None = None,
    provider_hint: str | None = None,
    probe_timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_S,
) -> OnboardReport:
    """End-to-end orchestrator. Returns an :class:`OnboardReport`.

    Never raises on probe failure; individual phase ``status`` fields carry
    the diagnostic. Raises :class:`OnboardEndpointError` when no endpoint
    could be resolved.
    """
    timeout = max(MIN_PROBE_TIMEOUT_S, float(probe_timeout_seconds))
    endpoint = resolve_endpoint(
        cfg,
        model_id,
        override_url=endpoint_override,
        provider_hint=provider_hint,
    )
    phases: list[PhaseResult] = []
    phase_a = _phase_a_reachability(endpoint, model_id, timeout=timeout)
    phases.append(phase_a)

    # If the upstream has the model under a different id (e.g. operator asked
    # for `gpt-5.5` but Azure exposes `gpt-5.5-2026-04-24`), downstream probes
    # should target the actual upstream id so they get meaningful answers.
    reachability_data = phase_a.data if isinstance(phase_a.data, dict) else {}
    reachability_raw = reachability_data.get("raw") if isinstance(reachability_data, dict) else {}
    upstream_id_for_probes: str = (
        str(reachability_data.get("upstream_id") or model_id)
        if isinstance(reachability_data, dict) and reachability_data.get("matched_via")
        else model_id
    )

    if not reachability_raw:
        phases.extend([
            _phase_b_reasoning(endpoint, upstream_id_for_probes, timeout=timeout),
            _phase_c_window(endpoint, upstream_id_for_probes, {}, timeout=timeout),
            _phase_d_modalities(endpoint, upstream_id_for_probes, timeout=timeout),
            _phase_e_pricing(endpoint, {}, {}),
        ])
        notes = [
            f"model id {model_id!r} not observed in upstream `/v1/models` payload; "
            "phase B/C/D/E probes may still report, but their results should be "
            "verified manually before applying."
        ]
        stub = _synthesise_stub(model_id, endpoint, phases)
        return OnboardReport(
            model_id=model_id,
            endpoint_name=endpoint.name,
            endpoint_url=endpoint.base_url,
            provider_hint=provider_hint,
            phases=phases,
            stub_entry=stub,
            notes=notes,
        )

    phase_b = _phase_b_reasoning(endpoint, upstream_id_for_probes, timeout=timeout)
    phases.append(phase_b)
    phase_c = _phase_c_window(endpoint, upstream_id_for_probes, phase_a.data, timeout=timeout)
    phases.append(phase_c)
    phase_d = _phase_d_modalities(endpoint, upstream_id_for_probes, timeout=timeout)
    phases.append(phase_d)
    phase_e = _phase_e_pricing(endpoint, phase_a.data, {})
    phases.append(phase_e)
    stub = _synthesise_stub(model_id, endpoint, phases)
    return OnboardReport(
        model_id=model_id,
        endpoint_name=endpoint.name,
        endpoint_url=endpoint.base_url,
        provider_hint=provider_hint,
        phases=phases,
        stub_entry=stub,
    )


# ---------------------------------------------------------------------------
# CLI renderer — turns an OnboardReport into the labelled output the
# task spec asks for.
# ---------------------------------------------------------------------------

def render_human_report(report: OnboardReport) -> str:
    lines: list[str] = []
    lines.append(f"=== Onboarding {report.model_id} ===")
    lines.append(f"Endpoint: {report.endpoint_url}")
    lines.append(f"Provider: {report.endpoint_name}")
    lines.append("")
    for phase in report.phases:
        lines.append(f"[Phase {phase.name.title().replace('_', ' ')}]")
        for detail in phase.details:
            lines.append(f"  {detail}")
        lines.append("")
    lines.append("[Proposed config entry]")
    lines.append(json.dumps(report.stub_entry, indent=2, sort_keys=False))
    lines.append("")
    lines.append("Apply? (--apply --yes required to commit)")
    if report.notes:
        lines.append("")
        lines.append("Notes:")
        for note in report.notes:
            lines.append(f"  - {note}")
    return "\n".join(lines) + "\n"


def phases_summary(report: OnboardReport) -> dict[str, str]:
    """Map phase-name -> status. Used by callers that want a flat receipt."""
    return {p.name: p.status for p in report.phases}


__all__: Iterable[str] = (
    "OnboardReport",
    "PhaseResult",
    "OnboardEndpointError",
    "apply_stub",
    "run_onboard",
    "render_human_report",
    "phases_summary",
    "resolve_endpoint",
    "PROVIDER_PRICING_URLS",
)
