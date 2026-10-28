"""Native typed-decision route metadata and request validation.

The d1 service is deliberately not presented as an OpenAI chat model.  This
module keeps the small, stable contract that Citadel needs to identify and
route its native ``system_one`` API while leaving model execution in the
loopback service.
"""

from __future__ import annotations

from collections.abc import Mapping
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


class DecisionRequestError(ValueError):
    """A deterministic client error in the native typed-decision schema."""

    def __init__(self, code: str, message: str, *, field: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field


def is_d1_endpoint(endpoint: Any) -> bool:
    """Return whether an endpoint is the pinned local d1 integration point."""

    name = str(getattr(endpoint, "name", "") or "").strip().lower()
    profile = str(getattr(endpoint, "capability_profile", "") or "").strip().lower()
    return name in D1_ENDPOINT_NAMES or profile in {"typed_decisions", "liquidai-d1"}


def is_d1_model(model_id: str) -> bool:
    """Recognize only the pinned d1 route names, not arbitrary endpoint models."""

    normalized = str(model_id or "").strip().lower()
    return normalized in {D1_ROUTE_MODEL, D1_SOURCE_MODEL.lower()}


def d1_catalog_metadata() -> dict[str, Any]:
    """Return explicit, immutable-in-practice metadata for catalog records."""

    return {
        "source_model": D1_SOURCE_MODEL,
        "revision": D1_REVISION,
        "typed_decision": {
            "api": D1_DECISIONS_PATH,
            "schema": D1_SCHEMA,
            "model": D1_SOURCE_MODEL,
            "revision": D1_REVISION,
            "output_tokens": 0,
        },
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
        if not isinstance(image, str) or not image.startswith("data:image/") or "," not in image:
            raise DecisionRequestError(
                "invalid_image",
                "images must use data:image/* data URLs; remote URLs and file paths are not accepted",
                field=f"images[{index}]",
            )
