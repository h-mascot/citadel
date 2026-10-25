"""Privacy-safe, bounded observability for the request-local failover router.

The router deliberately keeps this module at the edge of request execution.
Trace and metric sinks are best-effort: malformed values and sink failures are
sanitized or discarded and never become routing failures.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, field
import hashlib
import math
import re
from typing import Any


MAX_TRACE_ATTEMPTS = 64
MAX_TRACE_SKIPS = 256
MAX_TRACE_STRING = 128
MAX_TRACE_ID = 128
MAX_METRIC_NAME = 128
MAX_METRIC_LABEL = 64
MAX_METRIC_SERIES = 1024
MAX_METRIC_VALUE = 1_000_000_000
HASH_PREFIX = "h:"

_TEXT_RE = re.compile(r"[A-Za-z0-9._:/-]+\Z")
_REASONS = frozenset(
    {
        "unknown",
        "success",
        "timeout",
        "rate_limit",
        "rate_limited",
        "overload",
        "overloaded",
        "upstream_error",
        "server_error",
        "connection_error",
        "auth",
        "authentication",
        "invalid_request",
        "content_filter",
        "api_unsupported",
        "capability_unsupported",
        "same_failure_domain",
        "model_circuit_open",
        "endpoint_circuit_open",
        "account_circuit_open",
        "circuit_capacity_exhausted",
        "circuit_clock_unavailable",
        "safety",
        "ambiguous",
        "client_disconnect",
        "not_ready",
        "route_throttled",
        "route_fairness_denied",
        "account_unavailable",
        "account_rate_limited",
        "account_capacity_exhausted",
        "affinity_history_required",
        "deadline_insufficient",
        "disabled",
    }
)
_SCOPES = frozenset({"request", "model", "failure_domain", "account", "none"})
_COMMITMENT_STATES = frozenset({"uncommitted", "client_headers", "client_body"})
_OUTCOMES = frozenset({"success", "retryable", "terminal", "exhausted", "skipped"})
_SENSITIVE_LABEL_PARTS = frozenset(
    {
        "account",
        "endpoint",
        "principal",
        "conversation",
        "thread",
        "token",
        "oauth",
        "cookie",
        "path",
        "prompt",
        "body",
        "idempotency",
        "failure_domain",
        "provider",
        "url",
    }
)


def _bounded_text(value: Any, *, default: str = "unknown", limit: int = MAX_TRACE_STRING) -> str:
    if not isinstance(value, str) or not value:
        return default
    value = value[:limit]
    # Control characters and multiline values are not useful in structured
    # logs and can smuggle unbounded content into downstream sinks.
    value = "".join(char if 32 <= ord(char) < 127 else "_" for char in value)
    return value or default


def _public_model(value: Any) -> str:
    value = _bounded_text(value)
    # Provider/model labels are safe public routing labels; keep the model
    # portion in the per-attempt trace while provider identity is hashed.
    if "/" in value:
        value = value.rsplit("/", 1)[-1]
    return value


def hash_identifier(value: Any) -> str | None:
    """Return a short deterministic identifier hash without exposing input."""

    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch(r"h:[0-9a-f]{16}", value):
        return _bounded_text(value, limit=MAX_TRACE_STRING)
    if not isinstance(value, str):
        value = repr(value)
    # A domain separator avoids making these hashes interchangeable with
    # hashes emitted by unrelated components.
    digest = hashlib.sha256(("citadel-observability:" + value).encode("utf-8")).hexdigest()
    return HASH_PREFIX + digest[:16]


def _bounded_int(value: Any, *, default: int = 0, maximum: int = MAX_METRIC_VALUE) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(0, min(value, maximum))


def _bounded_status(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 100 <= value <= 599:
        return None
    return value


def _reason(value: Any) -> str:
    value = getattr(value, "value", value)
    return value if isinstance(value, str) and value in _REASONS else "unknown"


def _scope(value: Any) -> str | None:
    value = getattr(value, "value", value)
    return value if isinstance(value, str) and value in _SCOPES else None


def _bool(value: Any) -> bool:
    return value if isinstance(value, bool) else False


def _safe_hash_field(record: Mapping[str, Any], hash_name: str, raw_name: str) -> str | None:
    raw = record.get(hash_name)
    if raw is None:
        raw = record.get(raw_name)
    return hash_identifier(raw)


def _sanitize_attempt(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Project one router attempt onto the public bounded trace schema."""

    if not isinstance(raw, Mapping):
        raw = {}
    result: dict[str, Any] = {
        "ordinal": max(1, _bounded_int(raw.get("ordinal"), default=1, maximum=MAX_TRACE_ATTEMPTS)),
        "target_model": _public_model(raw.get("target_model", raw.get("model"))),
        "provider_kind": hash_identifier(
            raw.get("provider_hash", raw.get("provider_kind", raw.get("provider")))
        ),
        "failure_domain_hash": hash_identifier(
            raw.get("failure_domain_hash", raw.get("failure_domain", raw.get("failure_domain_id")))
        ),
        "gate_outcome": _bounded_text(raw.get("gate_outcome"), default="unknown"),
        "dispatched": _bool(raw.get("dispatched")),
        "started_at": None,
        "latency_ms": _bounded_int(raw.get("latency_ms"), maximum=MAX_METRIC_VALUE),
        "status_code": _bounded_status(raw.get("status_code")),
        "reason": _reason(raw.get("reason")),
        "failure_scope": _scope(raw.get("failure_scope")),
        "retryable": _bool(raw.get("retryable")),
        "ambiguous": _bool(raw.get("ambiguous")),
        "commitment_state": (
            raw.get("commitment_state")
            if isinstance(raw.get("commitment_state"), str)
            and raw.get("commitment_state") in _COMMITMENT_STATES
            else "client_headers"
        ),
        "committed": _bool(raw.get("committed")),
        "upstream_output_seen": _bool(raw.get("upstream_output_seen")),
        "tool_output_seen": _bool(raw.get("tool_output_seen")),
        "tool_execution_started": _bool(raw.get("tool_execution_started")),
        "irreversible_action": _bool(raw.get("irreversible_action")),
        "accepted_response": _bool(raw.get("accepted_response")),
        "client_disconnected": _bool(raw.get("client_disconnected")),
        "outcome": raw.get("outcome")
        if isinstance(raw.get("outcome"), str) and raw.get("outcome") in _OUTCOMES
        else "unknown",
    }
    started = raw.get("started_at")
    if isinstance(started, (int, float)) and not isinstance(started, bool) and math.isfinite(started):
        result["started_at"] = float(started)
    account_hash = hash_identifier(raw.get("account_hash", raw.get("account_id", raw.get("account"))))
    if account_hash is not None:
        result["account_hash"] = account_hash
    idempotency_hash = hash_identifier(
        raw.get("idempotency_key_hash", raw.get("idempotency_key", raw.get("idempotency")))
    )
    if idempotency_hash is not None:
        result["idempotency_key_hash"] = idempotency_hash

    # These optional decision fields are useful for accurate diagnostics but
    # remain bounded and enum/value-only.
    for name in ("retry_after_ms", "backoff_ms", "remaining_budget_ms"):
        if name in raw:
            result[name] = _bounded_int(raw.get(name), maximum=MAX_METRIC_VALUE)
    for name in ("circuit_decision", "circuit_state"):
        if name in raw:
            result[name] = _bounded_text(raw.get(name), default="unknown")
    return result


@dataclass(slots=True)
class RoutingTrace:
    """Mutable request-local trace that emits a sanitized immutable snapshot."""

    trace_id: str
    requested_alias_or_model: str
    api_kind: str | None = None
    failover_mode: str | None = None
    failover_count: int = 0
    final_model: str | None = None
    final_account_hash: str | None = None
    final_reason: str | None = None
    final_status: int | None = None
    continuity: str | None = None
    outcome: str = "success"
    attempts: list[dict[str, Any]] = field(default_factory=list)
    skipped_candidates: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.trace_id = _bounded_text(self.trace_id, default="unknown", limit=MAX_TRACE_ID)
        self.requested_alias_or_model = _bounded_text(self.requested_alias_or_model)
        self.api_kind = _bounded_text(self.api_kind, default="unknown") if self.api_kind else None
        self.failover_mode = _bounded_text(self.failover_mode, default="unknown") if self.failover_mode else None
        self.failover_count = _bounded_int(self.failover_count, maximum=MAX_TRACE_ATTEMPTS)

    def add_attempt(self, attempt: Mapping[str, Any] | None = None, **fields: Any) -> None:
        if len(self.attempts) >= MAX_TRACE_ATTEMPTS:
            return
        raw = dict(attempt or {})
        raw.update(fields)
        self.attempts.append(_sanitize_attempt(raw))

    record_attempt = add_attempt

    def add_skip(self, candidate: Any = None, reason: Any = None, **fields: Any) -> None:
        if len(self.skipped_candidates) >= MAX_TRACE_SKIPS:
            return
        if isinstance(candidate, Mapping):
            raw = dict(candidate)
            raw.update(fields)
            candidate = raw.get("target_model", raw.get("model"))
            reason = raw.get("reason", reason)
        self.skipped_candidates.append(
            {
                "model": _public_model(candidate),
                "reason": _reason(reason),
                "skipped": True,
            }
        )

    record_skip = add_skip

    def finalize(
        self,
        *,
        final_model: Any = None,
        final_account_hash: Any = None,
        final_reason: Any = None,
        final_status: Any = None,
        failover_count: Any = None,
        continuity: Any = None,
        outcome: Any = None,
    ) -> dict[str, Any]:
        if final_model is not None:
            self.final_model = _bounded_text(final_model)
        if final_account_hash is not None:
            self.final_account_hash = hash_identifier(final_account_hash)
        if final_reason is not None:
            self.final_reason = _reason(final_reason)
        self.final_status = _bounded_status(final_status) if final_status is not None else self.final_status
        if failover_count is not None:
            self.failover_count = _bounded_int(failover_count, maximum=MAX_TRACE_ATTEMPTS)
        if continuity is not None:
            value = _bounded_text(continuity, default="unknown")
            self.continuity = value if value in {"new", "sticky", "reconstructed"} else "unknown"
        if outcome is not None:
            self.outcome = outcome if isinstance(outcome, str) and outcome in _OUTCOMES else "unknown"
        if self.final_reason is None:
            self.final_reason = "success" if self.outcome == "success" else "unknown"
        payload: dict[str, Any] = {
            "trace_id": self.trace_id,
            "requested_alias_or_model": self.requested_alias_or_model,
            "api_kind": self.api_kind,
            "failover_mode": self.failover_mode,
            "failover_count": self.failover_count,
            "final_model": self.final_model,
            "final_account_hash": hash_identifier(self.final_account_hash),
            "final_reason": self.final_reason,
            "final_status": self.final_status,
            "continuity": self.continuity,
            "attempts": [dict(attempt) for attempt in self.attempts[:MAX_TRACE_ATTEMPTS]],
            "skipped_candidates": [
                dict(candidate) for candidate in self.skipped_candidates[:MAX_TRACE_SKIPS]
            ],
            "outcome": self.outcome,
        }
        return payload

    snapshot = finalize
    to_dict = finalize

    @classmethod
    def from_result(cls, plan: Any, result: Any) -> "RoutingTrace":
        requirements = getattr(plan, "capability_requirements", None)
        trace = cls(
            getattr(result, "trace_id", getattr(plan, "trace_id", "unknown")),
            getattr(result, "requested_model", getattr(plan, "requested_model", "unknown")),
            api_kind=getattr(requirements, "api_kind", None),
            failover_mode=getattr(plan, "failover_mode", None),
            failover_count=getattr(result, "failover_count", 0),
        )
        for attempt in getattr(result, "attempts", ()) or ():
            trace.add_attempt(attempt)
        for candidate in getattr(result, "skipped_candidates", ()) or ():
            trace.add_skip(candidate)
        return trace


class TraceCollector:
    """Small in-memory bounded sink useful for tests and local diagnostics."""

    def __init__(self, *, max_traces: int = 256) -> None:
        self.max_traces = max(1, min(int(max_traces), MAX_TRACE_SKIPS))
        self.traces: list[dict[str, Any]] = []

    def record(self, trace: Mapping[str, Any] | RoutingTrace) -> None:
        payload = trace.finalize() if isinstance(trace, RoutingTrace) else dict(trace)
        if len(self.traces) >= self.max_traces:
            del self.traces[: len(self.traces) - self.max_traces + 1]
        self.traces.append(payload)

    emit = record
    record_trace = record

    def __call__(self, trace: Mapping[str, Any]) -> None:
        self.record(trace)


@dataclass(slots=True)
class ObservabilityHooks:
    """Composable trace/metric sinks used by applications embedding Citadel."""

    trace: Any = None
    metrics: "BoundedMetrics | None" = None

    def record(self, payload: Mapping[str, Any]) -> None:
        publish_observability(self.trace, payload)


class BoundedMetrics:
    """Bounded counter/gauge store with privacy-safe label normalization."""

    def __init__(self, *, max_series: int = MAX_METRIC_SERIES) -> None:
        self.max_series = max(1, min(int(max_series), MAX_METRIC_SERIES))
        self._series: OrderedDict[str, OrderedDict[str, float]] = OrderedDict()

    @staticmethod
    def _metric_name(name: Any) -> str:
        value = _bounded_text(name, default="unknown", limit=MAX_METRIC_NAME)
        return value if re.fullmatch(r"[A-Za-z_:][A-Za-z0-9_:.-]*", value) else "unknown"

    @staticmethod
    def _label(key: Any, value: Any) -> tuple[str, str]:
        key_text = _bounded_text(key, default="unknown", limit=MAX_METRIC_LABEL)
        key_text = re.sub(r"[^A-Za-z0-9_:.-]", "_", key_text)
        parts = set(key_text.lower().split("_"))
        if any(part in _SENSITIVE_LABEL_PARTS for part in parts) or any(
            part in key_text.lower() for part in _SENSITIVE_LABEL_PARTS
        ):
            return key_text, hash_identifier(value) or "h:unknown"
        if key_text in {"model", "requested_model", "final_model"}:
            return key_text, _public_model(value)
        return key_text, _bounded_text(value)

    def increment(self, name: Any, labels: Mapping[str, Any] | None = None, value: Any = 1) -> bool:
        metric = self._metric_name(name)
        try:
            amount = float(value)
        except (TypeError, ValueError, OverflowError):
            return False
        if not math.isfinite(amount):
            return False
        labels = labels if isinstance(labels, Mapping) else {}
        normalized = tuple(sorted(self._label(key, val) for key, val in labels.items()))[:16]
        label_key = repr(normalized)[:MAX_METRIC_LABEL * 8]
        bucket = self._series.setdefault(metric, OrderedDict())
        if label_key not in bucket and sum(len(item) for item in self._series.values()) >= self.max_series:
            return False
        bucket[label_key] = max(-MAX_METRIC_VALUE, min(MAX_METRIC_VALUE, bucket.get(label_key, 0.0) + amount))
        return True

    observe = increment

    def snapshot(self) -> dict[str, dict[str, float]]:
        return {name: dict(bucket) for name, bucket in self._series.items()}

    def clear(self) -> None:
        self._series.clear()


MetricsRegistry = BoundedMetrics
TraceSink = TraceCollector
Observability = TraceCollector


def build_exhaustion_response(
    *,
    trace_id: Any,
    failure: Any,
    failover_count: Any,
    attempts: Any = (),
    skipped_candidates: Any = (),
    status_code: Any = None,
    reset_at: Any = None,
    retry_after_ms: Any = None,
) -> dict[str, Any]:
    """Build the public bounded exhaustion body; no request/upstream data enters."""

    status = _bounded_status(status_code) or _bounded_status(getattr(failure, "status_code", None)) or 503
    reason = _reason(getattr(failure, "reason", None))
    if status == 429 or reason in {"rate_limit", "rate_limited"}:
        reason = "rate_limited"
    elif status == 504:
        reason = "deadline_insufficient" if reason == "unknown" else reason
    candidates: list[dict[str, Any]] = []
    try:
        raw_candidates = list(skipped_candidates or ()) + list(attempts or ())
    except (TypeError, ValueError):
        raw_candidates = []
    for raw in raw_candidates:
        if len(candidates) >= MAX_TRACE_SKIPS:
            break
        if not isinstance(raw, Mapping):
            continue
        model = raw.get("model", raw.get("target_model"))
        item_reason = _reason(raw.get("reason", reason))
        if item_reason == "rate_limit":
            item_reason = "rate_limited"
        candidates.append({"model": _public_model(model), "reason": item_reason})
    # Keep the body deterministic when the caller has no candidate records.
    if not candidates:
        candidates.append({"model": "unknown", "reason": reason})
    error: dict[str, Any] = {
        "type": "citadel_routing_exhausted",
        "code": "all_candidates_exhausted",
        "message": "No eligible upstream route completed before client commitment.",
        "trace_id": _bounded_text(trace_id, default="unknown", limit=MAX_TRACE_ID),
        "retryable": status in {429, 503, 504},
        "failover_count": _bounded_int(failover_count, maximum=MAX_TRACE_ATTEMPTS),
        "reset_at": _bounded_text(reset_at, default="unknown") if reset_at is not None else None,
        "retry_after_ms": _bounded_int(retry_after_ms, maximum=MAX_METRIC_VALUE)
        if retry_after_ms is not None
        else None,
        "candidates": candidates,
    }
    return {"error": error}


def response_headers(*, trace_id: Any, final_model: Any, failover_count: Any, enabled: bool = True) -> dict[str, str]:
    if not enabled:
        return {}
    headers = {
        "X-Citadel-Trace-Id": _bounded_text(trace_id, default="unknown", limit=MAX_TRACE_ID),
        "X-Citadel-Failover-Count": str(_bounded_int(failover_count, maximum=MAX_TRACE_ATTEMPTS)),
    }
    if final_model is not None:
        headers["X-Citadel-Final-Model"] = _bounded_text(final_model)
    return headers


def publish_observability(sink: Any, trace: Mapping[str, Any]) -> None:
    """Best-effort sink dispatch; telemetry can never throw into routing."""

    if sink is None:
        return
    try:
        callback = None
        for name in ("record", "record_trace", "emit", "emit_trace"):
            candidate = getattr(sink, name, None)
            if callable(candidate):
                callback = candidate
                break
        if callback is None and callable(sink):
            callback = sink
        if callback is not None:
            callback(dict(trace))
        metrics = getattr(sink, "metrics", None)
        if isinstance(metrics, BoundedMetrics):
            metrics.increment(
                "citadel_route_requests_total",
                {
                    "api": trace.get("api_kind"),
                    "requested_model": trace.get("requested_alias_or_model"),
                    "final_model": trace.get("final_model"),
                    "outcome": trace.get("outcome"),
                },
            )
    except Exception:
        return
