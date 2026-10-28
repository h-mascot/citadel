"""Fail-closed principal and cross-boundary failover policy primitives.

This module is intentionally not wired into the HTTP server yet. A future
router can inject a trusted identity resolver, check pool authorization, and
then evaluate an immutable data-class transition decision.

Client attribution headers such as X-Citadel-Caller are observability input
only and never create a principal or grant an authorization group.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
import hashlib
from typing import Any, Protocol, runtime_checkable


_UNKNOWN = "unknown"
_HASH_DOMAIN = "citadel-principal-v1:\x00"


def _label(value: Any, name: str, *, unknown: bool = False) -> str:
    if isinstance(value, Enum):
        value = value.value
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    value = value.strip().lower()
    if not value:
        if unknown:
            return _UNKNOWN
        raise ValueError(f"{name} must be non-empty")
    return value


def hash_principal_identifier(stable_id: str | None) -> str | None:
    """Hash a stable ID for affinity/traces without returning the raw value."""

    if stable_id is None:
        return None
    if not isinstance(stable_id, str) or not stable_id:
        return None
    digest = hashlib.sha256((_HASH_DOMAIN + stable_id).encode("utf-8")).hexdigest()
    return "h:" + digest[:24]


sanitize_principal_identifier = hash_principal_identifier
sanitize_principal_id = hash_principal_identifier
principal_affinity_key = hash_principal_identifier


@dataclass(frozen=True, slots=True, repr=False)
class PrincipalContext:
    """Immutable trusted identity snapshot and its authorization groups."""

    stable_id: str
    authorization_groups: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if not isinstance(self.stable_id, str) or not self.stable_id:
            raise ValueError("stable_id must be a non-empty string")
        if isinstance(self.authorization_groups, (str, bytes)):
            raise TypeError("authorization_groups must be an iterable of strings")
        try:
            groups = frozenset(_label(item, "authorization group") for item in self.authorization_groups)
        except TypeError as error:
            raise TypeError("authorization_groups must be an iterable of strings") from error
        object.__setattr__(self, "authorization_groups", groups)

    @property
    def principal_hash(self) -> str:
        return hash_principal_identifier(self.stable_id) or "h:unknown"

    def authorized_for(self, authorization_group: str | None) -> bool:
        if not isinstance(authorization_group, str) or not authorization_group.strip():
            return False
        return authorization_group.strip().lower() in self.authorization_groups

    def __repr__(self) -> str:
        return (
            "PrincipalContext("
            f"principal_hash={self.principal_hash!r}, "
            f"authorization_groups={self.authorization_groups!r})"
        )


@runtime_checkable
class TrustedPrincipalResolver(Protocol):
    """Owning authentication boundary used to resolve a trusted principal."""

    def resolve(self, request: Any = None) -> PrincipalContext | None:
        ...


def resolve_trusted_principal(
    resolver: TrustedPrincipalResolver | None,
    request: Any = None,
    *,
    client_headers: Mapping[str, Any] | None = None,
) -> PrincipalContext | None:
    """Resolve only through the injected resolver; fail closed on any error.

    client_headers is deliberately ignored, including X-Citadel-Caller.
    """

    del client_headers
    callback = getattr(resolver, "resolve", None) if resolver is not None else None
    if not callable(callback):
        return None
    try:
        result = callback(request)
    except Exception:  # noqa: BLE001 - resolver failure is an auth denial
        return None
    return result if isinstance(result, PrincipalContext) else None


resolve_principal = resolve_trusted_principal


@dataclass(frozen=True, slots=True, repr=False)
class AuthorizationDecision:
    allowed: bool
    reason: str
    authorization_group: str | None = None
    principal_hash: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.allowed, bool):
            raise TypeError("allowed must be a boolean")
        if not isinstance(self.reason, str) or not self.reason:
            raise ValueError("reason must be non-empty")
        if self.authorization_group is not None:
            object.__setattr__(
                self, "authorization_group",
                _label(self.authorization_group, "authorization_group"),
            )

    def __bool__(self) -> bool:
        return self.allowed

    def __repr__(self) -> str:
        return (
            "AuthorizationDecision("
            f"allowed={self.allowed!r}, reason={self.reason!r}, "
            f"authorization_group={self.authorization_group!r}, "
            f"principal_hash={self.principal_hash!r})"
        )


def authorize_group(
    principal: PrincipalContext | None,
    authorization_group: str | None,
) -> AuthorizationDecision:
    """Authorize a pool group using only trusted principal state."""

    if principal is None:
        return AuthorizationDecision(False, "missing_trusted_principal", authorization_group)
    if not isinstance(authorization_group, str) or not authorization_group.strip():
        return AuthorizationDecision(False, "missing_authorization_group")
    group = authorization_group.strip().lower()
    if group not in principal.authorization_groups:
        return AuthorizationDecision(
            False, "authorization_group_denied", group, principal.principal_hash
        )
    return AuthorizationDecision(True, "authorized", group, principal.principal_hash)


def authorize_pool_use(
    principal_or_resolver: PrincipalContext | TrustedPrincipalResolver | None = None,
    authorization_group: str | None = None,
    *,
    principal: PrincipalContext | None = None,
    resolver: TrustedPrincipalResolver | None = None,
    request: Any = None,
    client_headers: Mapping[str, Any] | None = None,
) -> AuthorizationDecision:
    """Run the default-deny group gate before account-pool selection."""

    if resolver is None and principal is None and not isinstance(
        principal_or_resolver, PrincipalContext
    ):
        resolver = principal_or_resolver  # type: ignore[assignment]
    if resolver is not None:
        principal = resolve_trusted_principal(
            resolver, request, client_headers=client_headers
        )
    elif principal is None and isinstance(principal_or_resolver, PrincipalContext):
        principal = principal_or_resolver
    return authorize_group(principal, authorization_group)


check_authorization_group = authorize_group


def is_authorized_for_group(
    principal: PrincipalContext | None, authorization_group: str | None
) -> bool:
    return bool(authorize_group(principal, authorization_group))


@dataclass(frozen=True, slots=True)
class RequestDataClassification:
    """Immutable normalized request data classification."""

    data_class: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "data_class", _label(self.data_class, "data_class"))

    @property
    def classification(self) -> str:
        return self.data_class

    @property
    def value(self) -> str:
        return self.data_class


RequestDataClass = RequestDataClassification
DataClassification = RequestDataClassification


@dataclass(frozen=True, slots=True)
class TransitionRule:
    """One exact alias/class/provider/domain allowlist entry."""

    alias: str
    data_class: str
    source_provider: str
    source_failure_domain: str
    destination_provider: str
    destination_failure_domain: str

    def __post_init__(self) -> None:
        for name in (
            "alias",
            "data_class",
            "source_provider",
            "source_failure_domain",
            "destination_provider",
            "destination_failure_domain",
        ):
            object.__setattr__(self, name, _label(getattr(self, name), name))

    @property
    def source(self) -> tuple[str, str]:
        return self.source_provider, self.source_failure_domain

    @property
    def destination(self) -> tuple[str, str]:
        return self.destination_provider, self.destination_failure_domain


def _rule(value: Any) -> TransitionRule | None:
    if isinstance(value, TransitionRule):
        return value
    if isinstance(value, Mapping):
        source = value.get("source")
        destination = value.get("destination")
        source_provider = value.get("source_provider", value.get("from_provider"))
        source_domain = value.get("source_failure_domain", value.get("from_failure_domain"))
        destination_provider = value.get("destination_provider", value.get("to_provider"))
        destination_domain = value.get("destination_failure_domain", value.get("to_failure_domain"))
        if isinstance(source, (tuple, list)) and len(source) == 2:
            source_provider, source_domain = source
        if isinstance(destination, (tuple, list)) and len(destination) == 2:
            destination_provider, destination_domain = destination
        try:
            return TransitionRule(
                value.get("alias"),
                value.get("data_class", value.get("classification")),
                source_provider,
                source_domain,
                destination_provider,
                destination_domain,
            )
        except (TypeError, ValueError):
            return None
    if isinstance(value, (tuple, list)) and len(value) == 6:
        try:
            return TransitionRule(*value)
        except (TypeError, ValueError):
            return None
    return None


@dataclass(frozen=True, slots=True, init=False)
class CrossProviderPolicy:
    """Immutable exact-match transition allowlist; empty means deny all."""

    allowed_transitions: frozenset[TransitionRule]

    def __init__(
        self,
        allowed_transitions: Iterable[Any] | Mapping[Any, Any] | None = None,
        *,
        allowlist: Iterable[Any] | Mapping[Any, Any] | None = None,
    ) -> None:
        if allowed_transitions is not None and allowlist is not None:
            raise ValueError("provide only one transition allowlist")
        raw = allowed_transitions if allowed_transitions is not None else allowlist
        if isinstance(raw, Mapping):
            values = (key for key, enabled in raw.items() if enabled)
        elif raw is None or isinstance(raw, (str, bytes)):
            values = ()
        else:
            values = raw
        rules = frozenset(item for item in (_rule(value) for value in values) if item is not None)
        object.__setattr__(self, "allowed_transitions", rules)

    def allows(
        self,
        alias: str,
        data_classification: RequestDataClassification | str,
        source_provider: str,
        source_failure_domain: str,
        destination_provider: str,
        destination_failure_domain: str,
    ) -> bool:
        try:
            data_class = (
                data_classification.data_class
                if isinstance(data_classification, RequestDataClassification)
                else _label(data_classification, "data_class")
            )
            candidate = TransitionRule(
                alias,
                data_class,
                source_provider,
                source_failure_domain,
                destination_provider,
                destination_failure_domain,
            )
        except (TypeError, ValueError):
            return False
        return candidate in self.allowed_transitions

    is_allowlisted = allows


TransitionPolicy = CrossProviderPolicy
CrossProviderTransitionPolicy = CrossProviderPolicy


@dataclass(frozen=True, slots=True, repr=False)
class TransitionDecision:
    """Immutable authorization and data-boundary decision."""

    allowed: bool
    reason: str
    alias: str
    data_class: str
    source_provider: str
    source_failure_domain: str
    destination_provider: str
    destination_failure_domain: str
    principal_hash: str | None = None
    authorization_group: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.allowed, bool):
            raise TypeError("allowed must be a boolean")
        object.__setattr__(self, "alias", _label(self.alias, "alias"))
        object.__setattr__(self, "data_class", _label(self.data_class, "data_class"))
        for name in (
            "source_provider",
            "source_failure_domain",
            "destination_provider",
            "destination_failure_domain",
        ):
            object.__setattr__(self, name, _label(getattr(self, name), name, unknown=True))
        if self.authorization_group is not None:
            object.__setattr__(
                self, "authorization_group",
                _label(self.authorization_group, "authorization_group"),
            )

    @property
    def data_classification(self) -> RequestDataClassification:
        return RequestDataClassification(self.data_class)

    @property
    def source(self) -> tuple[str, str]:
        return self.source_provider, self.source_failure_domain

    @property
    def destination(self) -> tuple[str, str]:
        return self.destination_provider, self.destination_failure_domain

    def __bool__(self) -> bool:
        return self.allowed

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "alias": self.alias,
            "data_class": self.data_class,
            "source_provider": self.source_provider,
            "source_failure_domain": self.source_failure_domain,
            "destination_provider": self.destination_provider,
            "destination_failure_domain": self.destination_failure_domain,
            "principal_hash": self.principal_hash,
            "authorization_group": self.authorization_group,
        }

    def __repr__(self) -> str:
        return (
            "TransitionDecision("
            f"allowed={self.allowed!r}, reason={self.reason!r}, "
            f"alias={self.alias!r}, data_class={self.data_class!r}, "
            f"source={self.source!r}, destination={self.destination!r}, "
            f"principal_hash={self.principal_hash!r}, "
            f"authorization_group={self.authorization_group!r})"
        )


def evaluate_transition(
    alias: str,
    data_classification: RequestDataClassification | str | None = None,
    source_provider: str = "",
    source_failure_domain: str = "",
    destination_provider: str = "",
    destination_failure_domain: str = "",
    *,
    data_class: str | None = None,
    principal: PrincipalContext | None = None,
    resolver: TrustedPrincipalResolver | None = None,
    request: Any = None,
    client_headers: Mapping[str, Any] | None = None,
    authorization_group: str | None = None,
    policy: CrossProviderPolicy | None = None,
    allowlist: CrossProviderPolicy | Iterable[Any] | Mapping[Any, Any] | None = None,
) -> TransitionDecision:
    """Check principal authorization before same-boundary or allowlisted crossing."""

    if data_class is not None:
        if data_classification is not None:
            raise ValueError("provide only one data classification")
        data_classification = data_class
    try:
        normalized_class = (
            data_classification.data_class
            if isinstance(data_classification, RequestDataClassification)
            else _label(data_classification, "data_class")
        )
    except (TypeError, ValueError):
        normalized_class = _UNKNOWN

    if resolver is not None:
        principal = resolve_trusted_principal(
            resolver, request, client_headers=client_headers
        )
    auth = authorize_group(principal, authorization_group)
    values: dict[str, Any] = {
        "allowed": False,
        "reason": auth.reason,
        "alias": alias,
        "data_class": normalized_class,
        "source_provider": source_provider or _UNKNOWN,
        "source_failure_domain": source_failure_domain or _UNKNOWN,
        "destination_provider": destination_provider or _UNKNOWN,
        "destination_failure_domain": destination_failure_domain or _UNKNOWN,
        "principal_hash": auth.principal_hash,
        "authorization_group": auth.authorization_group,
    }
    if not auth:
        return TransitionDecision(**values)
    try:
        alias = _label(alias, "alias")
        source_provider = _label(source_provider, "source_provider")
        source_failure_domain = _label(source_failure_domain, "source_failure_domain")
        destination_provider = _label(destination_provider, "destination_provider")
        destination_failure_domain = _label(destination_failure_domain, "destination_failure_domain")
    except (TypeError, ValueError):
        values["reason"] = "invalid_transition_dimensions"
        return TransitionDecision(**values)
    values.update(
        alias=alias,
        source_provider=source_provider,
        source_failure_domain=source_failure_domain,
        destination_provider=destination_provider,
        destination_failure_domain=destination_failure_domain,
    )
    if source_provider == destination_provider and source_failure_domain == destination_failure_domain:
        values.update(allowed=True, reason="same_provider_and_failure_domain")
        return TransitionDecision(**values)
    if policy is None:
        policy = (
            allowlist
            if isinstance(allowlist, CrossProviderPolicy)
            else CrossProviderPolicy(allowlist)
        )
    if policy.allows(
        alias,
        normalized_class,
        source_provider,
        source_failure_domain,
        destination_provider,
        destination_failure_domain,
    ):
        values.update(allowed=True, reason="allowlisted_provider_or_failure_domain_transition")
    else:
        values["reason"] = "provider_or_failure_domain_transition_denied"
    return TransitionDecision(**values)


decide_transition = evaluate_transition
evaluate_failover_transition = evaluate_transition


def transition_allowed(*args: Any, **kwargs: Any) -> bool:
    return bool(evaluate_transition(*args, **kwargs))


__all__ = [
    "AuthorizationDecision",
    "CrossProviderPolicy",
    "CrossProviderTransitionPolicy",
    "DataClassification",
    "PrincipalContext",
    "RequestDataClass",
    "RequestDataClassification",
    "TransitionDecision",
    "TransitionPolicy",
    "TransitionRule",
    "TrustedPrincipalResolver",
    "authorize_group",
    "authorize_pool_use",
    "check_authorization_group",
    "decide_transition",
    "evaluate_failover_transition",
    "evaluate_transition",
    "hash_principal_identifier",
    "is_authorized_for_group",
    "principal_affinity_key",
    "resolve_principal",
    "resolve_trusted_principal",
    "sanitize_principal_id",
    "sanitize_principal_identifier",
    "transition_allowed",
]
