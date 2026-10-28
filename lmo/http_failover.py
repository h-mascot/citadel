"""HTTP boundary for policy-gated failover.

The existing HTTP proxy has a mature single-target path which performs
admission, accounting, translation, and downstream writes in one handler.
Failover cannot be added by swapping the target after that path starts: doing
so would double-count requests and could replay a response after commitment.

Until an attempt executor is wired at the boundary, explicit ``active``
policies therefore fail closed.  ``observe`` remains primary-only and is
annotated by the caller; it never issues an extra upstream request.  This
small gate makes the unfinished seam visible to operators instead of
silently pretending that the configured policy is active.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal


_POLICY_MODES = frozenset({"observe", "active"})


@dataclass(frozen=True, slots=True)
class HttpFailoverDecision:
    """The request-local decision made before legacy proxy side effects."""

    action: Literal["legacy", "observe", "active", "reject"]
    mode: str | None = None
    reason: str = ""
    status: int = 0
    error_type: str | None = None

    @property
    def blocked(self) -> bool:
        return self.action == "reject"

    @property
    def explicit(self) -> bool:
        return self.action != "legacy"

    def trace_fields(self) -> dict[str, str]:
        """Return bounded trace values; never include candidate or endpoint data."""

        if not self.explicit:
            return {}
        status = (
            "not_wired"
            if self.blocked
            else "observe_primary_only"
            if self.action == "observe"
            else "active"
        )
        return {
            "failover_mode": str(self.mode or "unknown"),
            "failover_status": status,
        }

    def error_payload(self, trace_id: str) -> dict[str, Any]:
        """Build the stable operator-facing error for a blocked active policy."""

        if not self.blocked:
            raise ValueError("only rejected decisions have an error payload")
        return {
            "error": {
                "type": self.error_type or "citadel_failover_not_wired",
                "code": "active_policy_not_wired",
                "message": (
                    "This model has an active failover policy, but the HTTP "
                    "attempt executor is not enabled."
                ),
                "trace_id": trace_id,
                "retryable": False,
            }
        }


class HttpFailoverBoundary:
    """Fail-closed gate separating explicit policies from legacy HTTP routing.

    This class intentionally does not accept a router or dispatch callback.
    The eventual integration must own a side-effect-free attempt dispatcher,
    capability metadata, transition policy, and the single final downstream
    write.  Keeping those concerns out of this gate prevents an accidental
    partial implementation from replaying committed responses.
    """

    def __init__(self, *, active_enabled: bool = False) -> None:
        self.active_enabled = bool(active_enabled)

    def evaluate(
        self,
        alias: Any,
        *,
        api_kind: str | None = None,
        streaming: bool = False,
    ) -> HttpFailoverDecision:
        """Return a bounded decision for one parsed alias.

        Direct model IDs, aliases without a policy, and ``fail_closed`` aliases
        retain the exact legacy one-target path.  A checked-in ``observe``
        policy is primary-only until static candidate evaluation is wired.
        An ``active`` policy is rejected before admission/accounting begins.
        """

        if alias is None:
            return HttpFailoverDecision("legacy")
        policy = getattr(alias, "failover", None)
        if policy is None or bool(getattr(alias, "fail_closed", True)):
            return HttpFailoverDecision("legacy")
        mode = getattr(policy, "mode", None)
        if mode not in _POLICY_MODES:
            # Config parsing rejects this, but default-deny if a test or
            # injected object bypasses the parser.
            return HttpFailoverDecision(
                "reject",
                mode=str(mode) if mode is not None else None,
                reason="invalid_policy_mode",
                status=503,
                error_type="citadel_failover_not_wired",
            )
        if mode == "observe":
            return HttpFailoverDecision(
                "observe",
                mode=mode,
                reason="observe_primary_only",
            )
        buffered_local_stream = bool(getattr(policy, "local_only", False))
        if self.active_enabled and (not streaming or buffered_local_stream) and api_kind in {None, "chat_completions"}:
            return HttpFailoverDecision("active", mode=mode, reason="active_policy")
        reason = (
            "streaming_attempt_executor_not_wired"
            if streaming
            else "api_attempt_executor_not_wired"
            if api_kind not in {None, "chat_completions"}
            else "active_policy_not_wired"
        )
        return HttpFailoverDecision(
            "reject",
            mode=mode,
            reason=reason,
            status=503,
            error_type="citadel_failover_not_wired",
        )


__all__ = ["HttpFailoverBoundary", "HttpFailoverDecision"]
