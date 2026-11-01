"""Native typed-decision route metadata and request validation.

The d1 service is deliberately not presented as an OpenAI chat model.  This
module keeps the small, stable contract that Citadel needs to identify and
route its native ``system_one`` API while leaving model execution in the
loopback service.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import hmac
import os
from pathlib import Path
import re
import stat
import threading
from typing import Any


D1_ALIAS = "citadel/d1-3b"
D1_ENDPOINT_NAMES = frozenset({"d1-3b", "liquidai-d1"})
D1_ROUTE_MODEL = "d1-3b"
D1_SOURCE_MODEL = "LiquidAI/d1-3B"
D1_REVISION = "051bcc464b01b9f92942b364d9586b0ef5912432"
D1_DECISIONS_PATH = "/v1/decisions"
D1_UPSTREAM_PATH = "/system_one"
D1_SCHEMA = "liquidai.system_one"
D1_ALIAS_DESCRIPTION = (
    "LiquidAI d1-3B native typed decisions; this model does not support chat, "
    "completions, or Responses API requests."
)

D1_CAPABILITIES: dict[str, bool] = {
    "typed_decisions": True,
    "chat": False,
    "completions": False,
    "responses": False,
}

D1_TYPED_PROFILES = frozenset({"typed_decisions", "liquidai-d1"})


@dataclass(frozen=True)
class DecisionProfile:
    """One pinned native decision model reachable through ``/v1/decisions``."""

    alias: str
    endpoint_names: frozenset[str]
    route_models: frozenset[str]
    source_model: str
    revision: str
    upstream_path: str
    description: str
    artifact_sha256: str | None = None
    # Local-only profiles route solely to a loopback local-inference endpoint
    # through a fail-closed alias with no failover or live discovery.
    local_only: bool = False
    upstream_timeout_seconds: float | None = None


D1_3B_PROFILE = DecisionProfile(
    alias=D1_ALIAS,
    endpoint_names=D1_ENDPOINT_NAMES,
    route_models=frozenset({D1_ROUTE_MODEL, D1_SOURCE_MODEL.lower()}),
    source_model=D1_SOURCE_MODEL,
    revision=D1_REVISION,
    upstream_path=D1_UPSTREAM_PATH,
    description=D1_ALIAS_DESCRIPTION,
)

# llama.cpp >= b11960 serves the official GGUF natively at /v1/systemone.
# That runtime ignores "multiple": true, so the request validator below must
# keep rejecting unknown question fields instead of forwarding them.
D1_2B_PROFILE = DecisionProfile(
    alias="citadel/d1-2b",
    endpoint_names=frozenset({"d1-2b"}),
    route_models=frozenset({"d1-2b"}),
    source_model="LiquidAI/d1-2B-GGUF",
    revision="e968f6575f0d4fad928312d7af15cad90fd365c0",
    upstream_path="/v1/systemone",
    description=(
        "LiquidAI d1-2B Q8_0 GGUF native typed decisions via local llama.cpp; "
        "noul, choice and score only. Chat, completions, and Responses are unsupported."
    ),
    artifact_sha256="073313d92b53b0ac8193db6e906cb3c78a98183d244b15b7b8f5426115c6738c",
    local_only=True,
    upstream_timeout_seconds=30.0,
)

DECISION_PROFILES: tuple[DecisionProfile, ...] = (D1_3B_PROFILE, D1_2B_PROFILE)


def decision_profile_for(endpoint: Any, model_id: str) -> DecisionProfile | None:
    """Return the pinned profile an endpoint model belongs to, if any."""

    name = str(getattr(endpoint, "name", "") or "").strip().lower()
    typed = str(getattr(endpoint, "capability_profile", "") or "").strip().lower() in D1_TYPED_PROFILES
    normalized = str(model_id or "").strip().lower()
    for profile in DECISION_PROFILES:
        if normalized in profile.route_models and (name in profile.endpoint_names or typed):
            return profile
    return None


def decision_profile_for_alias(alias_id: str | None) -> DecisionProfile | None:
    return next((profile for profile in DECISION_PROFILES if profile.alias == alias_id), None)


class DecisionRequestError(ValueError):
    """A deterministic client error in the native typed-decision schema."""

    def __init__(self, code: str, message: str, *, field: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field


_CLIENT_KEY_PATTERN = re.compile(r"^[A-Za-z0-9._~+/=-]{32,4096}$")


@dataclass(frozen=True)
class DecisionClient:
    """A credential that may only call ``POST /v1/decisions`` for listed aliases.

    The key lives in a private file outside any checkout and is read
    in-process; it is never taken from env, argv, or configuration text.
    """

    name: str
    api_key_file: Path
    allowed_aliases: frozenset[str]


def parse_decision_clients(raw: Any) -> tuple[DecisionClient, ...]:
    if raw in (None, []):
        return ()
    if not isinstance(raw, list):
        raise ValueError("decision_clients must be a list")
    known_aliases = {profile.alias for profile in DECISION_PROFILES}
    clients: list[DecisionClient] = []
    for index, item in enumerate(raw):
        where = f"decision_clients[{index}]"
        if not isinstance(item, Mapping) or set(item) != {"name", "api_key_file", "allowed_aliases"}:
            raise ValueError(f"{where} must contain exactly name, api_key_file, allowed_aliases")
        name = item["name"]
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", name):
            raise ValueError(f"{where}.name must be a short lowercase identifier")
        key_file = item["api_key_file"]
        if not isinstance(key_file, str) or not Path(key_file).expanduser().is_absolute():
            raise ValueError(f"{where}.api_key_file must be an absolute path")
        aliases = item["allowed_aliases"]
        if (
            not isinstance(aliases, list)
            or not aliases
            or any(not isinstance(alias, str) or alias not in known_aliases for alias in aliases)
        ):
            raise ValueError(f"{where}.allowed_aliases must list known decision aliases")
        clients.append(DecisionClient(name, Path(key_file).expanduser(), frozenset(aliases)))
    names = [client.name for client in clients]
    files = [client.api_key_file for client in clients]
    if len(set(names)) != len(names) or len(set(files)) != len(files):
        raise ValueError("decision_clients names and api_key_file paths must be unique")
    return tuple(clients)


class DecisionClientKeys:
    """Load decision-client keys with the same file rules as proxy-secret.sh.

    A key that is missing, a symlink, not 0600, not owned by the service
    user, oversized, or malformed never matches. Keys are re-read only when
    the file's identity changes.
    """

    def __init__(self, clients: tuple[DecisionClient, ...]) -> None:
        self._clients = clients
        self._cache: dict[str, tuple[tuple[int, ...], str | None]] = {}
        self._lock = threading.Lock()

    def match(self, authorization: str | None, *, proxy_token: str | None) -> DecisionClient | None:
        if not self._clients or not authorization or not authorization.startswith("Bearer "):
            return None
        presented = authorization[len("Bearer "):]
        matched = None
        for client in self._clients:
            key = self._key(client)
            if key and hmac.compare_digest(presented, key):
                matched = client
        # A decision-client key that equals the global proxy key would be
        # ambiguous; it never acts as a restricted credential.
        if matched is not None and proxy_token and hmac.compare_digest(presented, proxy_token):
            return None
        return matched

    def _key(self, client: DecisionClient) -> str | None:
        path = client.api_key_file
        try:
            st = os.lstat(path)
        except OSError:
            return None
        identity = _key_file_identity(st)
        with self._lock:
            cached = self._cache.get(client.name)
            if cached is not None and cached[0] == identity:
                return cached[1]
        key = None
        if _key_file_acceptable(st):
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                with os.fdopen(fd, "rb") as fh:
                    opened = os.fstat(fh.fileno())
                    raw = fh.read(4098)
                if _key_file_identity(opened) == identity and _key_file_acceptable(opened):
                    candidate = raw.decode("ascii").strip()
                else:
                    candidate = ""
            except (OSError, UnicodeDecodeError):
                candidate = ""
            if _CLIENT_KEY_PATTERN.match(candidate):
                key = candidate
        with self._lock:
            self._cache[client.name] = (identity, key)
        return key


def _key_file_identity(st: os.stat_result) -> tuple[int, ...]:
    # chmod/chown change ctime and mode but not mtime, so both are part of
    # the identity; otherwise a tightened or loosened file stays cached.
    return (st.st_dev, st.st_ino, st.st_mode, st.st_uid, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _key_file_acceptable(st: os.stat_result) -> bool:
    return (
        stat.S_ISREG(st.st_mode)
        and stat.S_IMODE(st.st_mode) == 0o600
        and st.st_uid == os.getuid()
        and st.st_size <= 4097
    )


def d1_catalog_metadata(profile: DecisionProfile = D1_3B_PROFILE) -> dict[str, Any]:
    """Return explicit, immutable-in-practice metadata for catalog records."""

    typed: dict[str, Any] = {
        "api": D1_DECISIONS_PATH,
        "schema": D1_SCHEMA,
        "model": profile.source_model,
        "revision": profile.revision,
        "output_tokens": 0,
    }
    if profile.artifact_sha256:
        typed["artifact_sha256"] = profile.artifact_sha256
    return {
        "source_model": profile.source_model,
        "revision": profile.revision,
        "typed_decision": typed,
    }


def is_typed_decision_record(record: Mapping[str, Any] | None) -> bool:
    if not record:
        return False
    capabilities = record.get("capabilities")
    if isinstance(capabilities, Mapping) and capabilities.get("typed_decisions") is True:
        return True
    metadata = record.get("metadata")
    return isinstance(metadata, Mapping) and isinstance(metadata.get("typed_decision"), Mapping)


def typed_decision_metadata(record: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not record:
        return None
    metadata = record.get("metadata")
    if isinstance(metadata, Mapping):
        typed = metadata.get("typed_decision")
        if isinstance(typed, Mapping):
            return dict(typed)
    return None


def validate_decision_request(body: Mapping[str, Any]) -> None:
    """Validate the native ``system_one`` JSON shape before admission/upstream."""

    allowed = {"model", "state", "questions", "images"}
    unknown = sorted(set(body) - allowed)
    if unknown:
        raise DecisionRequestError(
            "unsupported_field",
            f"unsupported field(s): {', '.join(unknown)}",
            field=unknown[0],
        )

    if "state" not in body:
        raise DecisionRequestError(
            "invalid_state",
            "state is required and may be any JSON value, including null",
            field="state",
        )

    questions = body.get("questions")
    if not isinstance(questions, Mapping) or not questions:
        raise DecisionRequestError(
            "invalid_questions",
            "questions must be a non-empty object",
            field="questions",
        )
    if len(questions) > 32:
        raise DecisionRequestError(
            "too_many_questions",
            "questions may contain at most 32 named questions",
            field="questions",
        )

    for name, question in questions.items():
        if not isinstance(name, str) or not name or len(name) > 128:
            raise DecisionRequestError(
                "invalid_question_name",
                "question names must be non-empty strings of at most 128 characters",
                field="questions",
            )
        if not isinstance(question, Mapping):
            raise DecisionRequestError(
                "invalid_question",
                "each question must be an object",
                field=f"questions.{name}",
            )
        question_unknown = sorted(set(question) - {"type", "instructions", "criteria"})
        if question_unknown:
            raise DecisionRequestError(
                "unsupported_field",
                f"unsupported field in question: {question_unknown[0]}",
                field=f"questions.{name}.{question_unknown[0]}",
            )
        kind = question.get("type")
        if kind not in {"noul", "choice", "score"}:
            raise DecisionRequestError(
                "invalid_question_type",
                "question type must be one of: noul, choice, score",
                field=f"questions.{name}.type",
            )
        instructions = question.get("instructions")
        if not isinstance(instructions, str) or not instructions.strip() or len(instructions) > 16_384:
            raise DecisionRequestError(
                "invalid_instructions",
                "instructions must be a non-empty string of at most 16384 characters",
                field=f"questions.{name}.instructions",
            )

        criteria = question.get("criteria")
        if kind == "noul":
            if criteria is not None:
                if (
                    not isinstance(criteria, Mapping)
                    or set(criteria) != {"true", "false"}
                    or any(not isinstance(value, str) or not value for value in criteria.values())
                ):
                    raise DecisionRequestError(
                        "invalid_criteria",
                        "noul criteria must map optional true/false keys to strings",
                        field=f"questions.{name}.criteria",
                    )
        elif kind == "choice":
            if not isinstance(criteria, Mapping) or not 2 <= len(criteria) <= 64:
                raise DecisionRequestError(
                    "invalid_criteria",
                    "choice criteria must be a non-empty object with at most 64 options",
                    field=f"questions.{name}.criteria",
                )
            if any(
                not isinstance(option, str)
                or not option
                or not isinstance(description, str)
                or not description
                for option, description in criteria.items()
            ):
                raise DecisionRequestError(
                    "invalid_criteria",
                    "choice criteria keys and descriptions must be non-empty strings",
                    field=f"questions.{name}.criteria",
                )
        else:
            if not isinstance(criteria, list) or not 2 <= len(criteria) <= 10:
                raise DecisionRequestError(
                    "invalid_criteria",
                    "score criteria must contain 2 to 10 ordered levels",
                    field=f"questions.{name}.criteria",
                )
            if any(not isinstance(level, str) or not 0 < len(level) <= 16384 for level in criteria):
                raise DecisionRequestError(
                    "invalid_criteria",
                    "score criteria levels must be non-empty strings",
                    field=f"questions.{name}.criteria",
                )

    images = body.get("images")
    if images is None:
        return
    if not isinstance(images, list) or len(images) > 4:
        raise DecisionRequestError(
            "invalid_images",
            "images must be a list containing at most 4 data URLs",
            field="images",
        )
    for index, image in enumerate(images):
        if not isinstance(image, str) or not _IMAGE_DATA_URL.match(image):
            raise DecisionRequestError(
                "invalid_image",
                "images must use data:image/*;base64 data URLs; remote URLs and file paths are not accepted",
                field=f"images[{index}]",
            )


_IMAGE_DATA_URL = re.compile(r"^data:image/[a-z0-9.+-]{1,32};base64,[A-Za-z0-9+/=\s]+$")


def decision_trace_metadata(body: Mapping[str, Any]) -> dict[str, Any]:
    """Sizes and shapes of a validated decision request, never its content."""

    questions = body.get("questions") if isinstance(body.get("questions"), Mapping) else {}
    images = body.get("images") if isinstance(body.get("images"), list) else []
    return {
        "decision_question_count": len(questions),
        "decision_question_types": sorted(
            {str(q.get("type")) for q in questions.values() if isinstance(q, Mapping)}
        ),
        "decision_image_count": len(images),
        "decision_image_bytes": sum(len(image) for image in images if isinstance(image, str)),
    }
