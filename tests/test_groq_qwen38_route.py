from __future__ import annotations

import json
from pathlib import Path

from lmo.config import EndpointConfig
from lmo.server import LMOHandler

ROOT = Path(__file__).parents[1]


def test_groq_qwen38_route_is_configured_fail_closed() -> None:
    config = json.loads((ROOT / "config" / "enterprise.example.json").read_text())

    endpoint = next(item for item in config["endpoints"] if item["name"] == "groq")
    assert endpoint["base_url"] == "https://api.groq.com/openai/v1"
    assert endpoint["kind"] == "openai"
    assert endpoint["auth_header"] is True
    assert endpoint["api_key_command"] == "/Users/enterprise/Code/citadel/scripts/groq-key-json.sh"
    assert endpoint["api_key_json_key"] == "GROQ_API_KEY"
    assert endpoint["allowed_models"] == ["qwen/qwen3.8-27b"]
    assert endpoint["static_models"] == ["qwen/qwen3.8-27b"]
    assert endpoint["static_only"] is False
    assert "User-Agent" in endpoint["headers"]
    assert endpoint["compat"]["dropParams"] == ["thinking"]

    alias = config["model_aliases"]["groq/qwen38-27b"]
    assert alias["target"] == "groq/qwen/qwen3.8-27b"
    assert alias["fail_closed"] is True
    assert alias["expose"] is True
    assert alias["max_concurrent_requests"] == 10

    policy = config["policies"]["groq/qwen/qwen3.8-27b"]
    assert policy["context_window"] == 131042
    assert policy["max_output_tokens"] == 16384
    assert policy["default_max_tokens"] == 1024
    assert policy["expose_to_openclaw"] is True
    assert policy["keep_resident"] is True


def test_groq_qwen38_strips_unsupported_thinking_param() -> None:
    handler = object.__new__(LMOHandler)
    endpoint = EndpointConfig(
        name="groq",
        base_url="https://api.groq.com/openai/v1",
        kind="openai",
        compat={"dropParams": ["thinking"]},
    )
    body = {
        "model": "groq/qwen38-27b",
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 64,
        "thinking": {"type": "disabled"},
    }

    upstream = handler._prepare_upstream_body(
        body,
        {"route_model": "qwen/qwen3.8-27b"},
        endpoint,
    )

    assert upstream["model"] == "qwen/qwen3.8-27b"
    assert "thinking" not in upstream
    assert body["thinking"] == {"type": "disabled"}
