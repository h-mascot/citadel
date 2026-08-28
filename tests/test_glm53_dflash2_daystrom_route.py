import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_glm53_dflash2_route_is_benchmark_only_fail_closed_daystrom_static_model():
    config = json.loads((ROOT / "config" / "enterprise.example.json").read_text())
    endpoint = next(item for item in config["endpoints"] if item["name"] == "daystrom-dspark")

    assert "glm-5.3-flash-dflash2" in endpoint["allowed_models"]
    assert "glm-5.3-flash-dflash2" in endpoint["static_models"]

    alias = config["model_aliases"]["daystrom/glm53-dflash2"]
    assert alias["target"] == "daystrom-dspark/glm-5.3-flash-dflash2"
    assert alias["fail_closed"] is True
    assert alias["expose"] is False
    assert alias["max_concurrent_requests"] == 1
    assert "11d73216cd636238e82e1d77fe1042ffab36e7fa" in alias["description"]
    assert "7d74cdd881ed7e32c31175984a67823127b66cfe" in alias["description"]

    policy = config["policies"]["daystrom-dspark/glm-5.3-flash-dflash2"]
    assert policy["benchmark_eligible"] is True
    assert policy["context_window"] == 262144
    assert policy["keep_resident"] is True
    assert policy["max_concurrent_requests"] == 1
    assert policy["unload_scope"] == "endpoint"
    assert policy["warmup_prompt"] == "Reply exactly: GLM53_DFLASH2_DAYSTROM_OK"
    assert policy["load_command"][policy["load_command"].index("--model") + 1] == "glm-5.3-flash-dflash2"
    assert policy["unload_command"][policy["unload_command"].index("--model") + 1] == "glm-5.3-flash-dflash2"
