import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_stopped_deepseek_alias_cannot_disrupt_active_lane() -> None:
    # REPOINT 2026-09-19: the active lane is the resident DeepSeek-v4.1-Flash-EXL3
    # (vLLM); deepseek-v4-flash-vision-exp-ablit is no longer loaded on dspark.
    config = json.loads((ROOT / "config" / "enterprise.example.json").read_text())
    aliases = config["model_aliases"]

    assert "daystrom/deepseek" not in aliases
    assert aliases["citadel/deepseek"]["target"] == (
        "daystrom-dspark-ablit/DeepSeek-v4.1-Flash-EXL3"
    )

    exported = {
        alias
        for alias, value in aliases.items()
        if not isinstance(value, dict) or value.get("expose", True)
    }
    assert "citadel/deepseek" in exported
    assert "daystrom/deepseek" not in exported
