from __future__ import annotations

from pathlib import Path
import json
import re
from typing import Any

# Values above this are usually tokenizer sentinel values, not served context.
MAX_REASONABLE_CONTEXT = 2_000_000

_CONTEXT_KEYS = (
    "contextWindow",
    "context_window",
    "context_length",
    "max_context_length",
    "max_context_tokens",
    "max_position_embeddings",
    "max_sequence_length",
    "seq_length",
    "n_ctx",
    "num_ctx",
    "model_max_length",
)
_OUTPUT_KEYS = (
    "maxTokens",
    "max_tokens",
    "max_output_tokens",
    "max_completion_tokens",
    "max_new_tokens",
)
_PRIMARY_CONFIG_KEYS = (
    "max_position_embeddings",
    "max_sequence_length",
    "seq_length",
    "n_ctx",
    "num_ctx",
    "context_length",
    "max_context_length",
)
_TOKENIZER_CONFIG_KEYS = ("model_max_length", "max_len", "max_length")


def _safe_int(value: Any, *, maximum: int = MAX_REASONABLE_CONTEXT) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    if parsed <= 0 or parsed > maximum:
        return None
    return parsed


def _containers(item: dict[str, Any]) -> list[dict[str, Any]]:
    out = [item]
    for key in ("metadata", "details", "parameters", "limits", "capabilities"):
        child = item.get(key)
        if isinstance(child, dict):
            out.append(child)
    return out


def metadata_from_model_item(item: Any) -> dict[str, Any]:
    """Extract OpenAI-ish context metadata from one /models item."""
    if not isinstance(item, dict):
        return {}
    result: dict[str, Any] = {}
    for container in _containers(item):
        if "context_window" not in result:
            for key in _CONTEXT_KEYS:
                value = _safe_int(container.get(key))
                if value:
                    result["context_window"] = value
                    result["context_source"] = f"endpoint:{key}"
                    break
        if "max_output_tokens" not in result:
            for key in _OUTPUT_KEYS:
                value = _safe_int(container.get(key))
                if value:
                    result["max_output_tokens"] = value
                    result["max_output_source"] = f"endpoint:{key}"
                    break
    return result


def parse_models_metadata(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    data = payload.get("data", payload.get("models", []))
    result: dict[str, dict[str, Any]] = {}
    if not isinstance(data, list):
        return result
    for item in data:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id") or item.get("name") or item.get("model")
        if not model_id:
            continue
        metadata = metadata_from_model_item(item)
        if metadata:
            result[str(model_id)] = metadata
    return result


def _normalise_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text())


def _metadata_from_config_dir(model_dir: Path, root: Path | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {}
    config_path = model_dir / "config.json"
    if config_path.exists():
        try:
            cfg = _read_json(config_path)
            for key in _PRIMARY_CONFIG_KEYS:
                value = _safe_int(cfg.get(key))
                if value:
                    result["context_window"] = value
                    rel = model_dir.relative_to(root) if root else model_dir
                    result["context_source"] = f"model_config:{rel}:config.json:{key}"
                    break
        except Exception as exc:  # noqa: BLE001 - metadata is best-effort
            result["metadata_error"] = f"config.json:{type(exc).__name__}: {exc}"
    if "context_window" not in result:
        tokenizer_path = model_dir / "tokenizer_config.json"
        if tokenizer_path.exists():
            try:
                tok = _read_json(tokenizer_path)
                for key in _TOKENIZER_CONFIG_KEYS:
                    value = _safe_int(tok.get(key))
                    if value:
                        result["context_window"] = value
                        rel = model_dir.relative_to(root) if root else model_dir
                        result["context_source"] = f"model_config:{rel}:tokenizer_config.json:{key}"
                        break
            except Exception as exc:  # noqa: BLE001 - metadata is best-effort
                result["metadata_error"] = f"tokenizer_config.json:{type(exc).__name__}: {exc}"
    return result


def _candidate_score(model_id: str, candidate: Path, root: Path) -> int:
    rel = str(candidate.relative_to(root))
    rel_lower = rel.lower()
    model_lower = model_id.lower()
    rel_norm = _normalise_name(rel)
    id_norm = _normalise_name(model_lower)
    name_norm = _normalise_name(candidate.name)
    if rel == model_id:
        return 1000
    if rel.lower() == model_id.lower():
        return 950
    if name_norm == id_norm:
        return 900
    if rel.lower().endswith("/" + model_id.lower()):
        return 850
    if id_norm and id_norm in rel_norm:
        return 700 + min(100, len(id_norm))
    for version in re.findall(r"qwen\d+\.\d+", model_lower):
        if version not in rel_lower:
            return 0
    query_sizes = set(re.findall(r"(?<![a-z0-9])(\d+(?:\.\d+)?)b(?!it)", model_lower))
    rel_sizes = set(re.findall(r"(?<![a-z0-9])(\d+(?:\.\d+)?)b(?!it)", rel_lower))
    if query_sizes and not query_sizes.issubset(rel_sizes):
        return 0
    tokens = [t for t in re.split(r"[^A-Za-z0-9]+", model_id.lower()) if len(t) >= 3]
    if len(tokens) < 2:
        return 0
    hits = sum(1 for t in tokens if t in rel_lower)
    if hits == len(tokens):
        return 500 + hits
    return 0


def metadata_from_model_roots(model_id: str, roots: list[Path]) -> dict[str, Any]:
    """Best-effort local HF/MLX config context discovery for a served model id."""
    direct = Path(model_id).expanduser()
    if direct.is_absolute() and direct.exists():
        target = direct if direct.is_dir() else direct.parent
        found = _metadata_from_config_dir(target)
        if found:
            return found

    best: tuple[int, Path, Path] | None = None
    for root in roots:
        root = root.expanduser()
        if not root.exists():
            continue
        exact = root / model_id
        if exact.exists():
            found = _metadata_from_config_dir(exact, root)
            if found:
                return found
        for config in root.rglob("config.json"):
            candidate = config.parent
            score = _candidate_score(model_id, candidate, root)
            if score and (best is None or score > best[0]):
                best = (score, candidate, root)
    if best:
        return _metadata_from_config_dir(best[1], best[2])
    return {}


def finalise_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """Add conservative defaults for consumers that require model limits."""
    result = dict(metadata)
    context = _safe_int(result.get("context_window"))
    if context is None:
        context = 32768
        result["context_source"] = result.get("context_source") or "fallback_safe_default"
    result["context_window"] = context
    output = _safe_int(result.get("max_output_tokens"))
    if output is None:
        output = min(context, 32768)
        result["max_output_source"] = result.get("max_output_source") or "fallback_min_context_32768"
    result["max_output_tokens"] = min(output, context)
    return result
