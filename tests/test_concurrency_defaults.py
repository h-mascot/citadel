import json
import pytest
from lmo.config import EndpointConfig, load_config
from lmo.onboard import _synthesise_stub, apply_stub

@pytest.mark.parametrize("default", [8, 10, 32])
def test_new_policy_inherits_configured_concurrency(tmp_path, default):
    p=tmp_path/"config.json"
    p.write_text(json.dumps({"policies":{"default":{"max_concurrent_requests":default},"cloud/new":{"context_window":32768},"local/small":{"max_concurrent_requests":1}}}))
    cfg=load_config(p)
    assert cfg.policies["cloud/new"].max_concurrent_requests == default
    assert cfg.policies["local/small"].max_concurrent_requests == 1

def test_onboard_apply_inherits_default_and_preserves_existing_cap(tmp_path):
    p=tmp_path/"config.json"
    p.write_text(json.dumps({"policies":{"default":{"max_concurrent_requests":10},"cloud/old":{"max_concurrent_requests":2}}}))
    endpoint=EndpointConfig(name="cloud",base_url="https://example.invalid/v1",kind="openai")
    for model in ("new", "old"):
        stub=_synthesise_stub(model,endpoint,[])
        assert "max_concurrent_requests" not in stub["policies"]["cloud/"+model]
        assert apply_stub(config_path=p,stub=stub)["applied"]
    cfg=load_config(p)
    assert cfg.policies["cloud/new"].max_concurrent_requests == 10
    assert cfg.policies["cloud/old"].max_concurrent_requests == 2

def test_missing_default_keeps_schema_default(tmp_path):
    p=tmp_path/"config.json"
    p.write_text(json.dumps({"policies":{"cloud/new":{}}}))
    assert load_config(p).policies["cloud/new"].max_concurrent_requests == 1
