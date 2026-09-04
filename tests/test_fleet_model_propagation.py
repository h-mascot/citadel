from __future__ import annotations

import json
import os
import plistlib
import stat
from pathlib import Path
from types import SimpleNamespace

import yaml

from lmo import cli
from lmo.catalog import ModelRecord
from lmo.config import CodexModelRoute, ModelAlias, load_config
from lmo.fleet_sync import (
    FleetSyncConfig,
    FleetTarget,
    attribution_headers_for_target,
    codex_route_records_from_config,
    hermes_provider_block,
    merge_openclaw_provider,
    openclaw_model_block,
    openclaw_provider_blocks,
    parse_fleet_sync_config,
    render_json,
    sha256_text,
    secure_target_file_mode,
    sync_fleet,
    sync_one_target,
    write_target_file,
)


def test_codex_gpt5_fleet_model_exposes_reasoning_controls():
    block = openclaw_model_block({
        "id": "citadel/luna",
        "provider": "openai-codex",
        "route_model": "gpt-5.6-luna",
    })

    assert block["reasoning"] is True


def test_merge_openclaw_provider_extends_restrictive_model_policy_with_explicit_refs():
    config = {
        "models": {"providers": {}},
        "agents": {
            "defaults": {
                "modelPolicy": {
                    "allow": ["existing/model", "citadel-all/*"],
                }
            }
        },
    }
    provider_blocks = {
        "citadel-all": {
            "models": [
                {"id": "citadel/luna"},
                {"id": "azure-openai-responses/gpt-5.6-luna"},
            ]
        }
    }

    updated = merge_openclaw_provider(config, provider_blocks)

    assert updated["agents"]["defaults"]["modelPolicy"]["allow"] == [
        "existing/model",
        "citadel-all/*",
        "citadel-all/citadel/luna",
        "citadel-all/azure-openai-responses/gpt-5.6-luna",
    ]


def test_merge_openclaw_provider_does_not_restrict_empty_model_policy():
    config = {
        "models": {"providers": {}},
        "agents": {"defaults": {"modelPolicy": {"allow": []}}},
    }

    updated = merge_openclaw_provider(
        config,
        {"citadel-all": {"models": [{"id": "citadel/luna"}]}},
    )

    assert updated["agents"]["defaults"]["modelPolicy"]["allow"] == []


def test_merge_openclaw_provider_prunes_stale_managed_policy_refs():
    config = {
        "models": {"providers": {}},
        "agents": {
            "defaults": {
                "modelPolicy": {
                    "allow": [
                        "existing/model",
                        "citadel-all/removed-model",
                        "citadel-frontier/*",
                    ],
                }
            }
        },
    }

    updated = merge_openclaw_provider(
        config,
        {"citadel-all": {"models": [{"id": "citadel/luna"}]}},
    )

    assert updated["agents"]["defaults"]["modelPolicy"]["allow"] == [
        "existing/model",
        "citadel-all/citadel/luna",
    ]


def test_merge_openclaw_provider_disables_tools_only_for_codex_routes():
    config = {
        "models": {"providers": {}},
        "tools": {
            "byProvider": {
                "other/model": {"profile": "coding"},
                "citadel-all/citadel/removed": {"deny": ["*"]},
                "citadel-frontier/citadel/removed": {"deny": ["*"]},
            }
        },
    }
    provider_blocks = {
        "citadel": {"models": [{"id": "citadel/luna"}, {"id": "public/tools-model"}]},
        "citadel-all": {"models": [{"id": "citadel/luna"}, {"id": "public/tools-model"}]},
    }

    updated = merge_openclaw_provider(
        config,
        provider_blocks,
        tool_free_model_ids={"citadel/luna"},
    )

    assert updated["tools"]["byProvider"] == {
        "other/model": {"profile": "coding"},
        "citadel/citadel/luna": {"deny": ["*"]},
        "citadel-all/citadel/luna": {"deny": ["*"]},
    }
    assert merge_openclaw_provider(
        updated,
        provider_blocks,
        tool_free_model_ids={"citadel/luna"},
    ) == updated


def test_merge_openclaw_provider_preserves_exact_policy_while_denying_tools():
    config = {
        "models": {"providers": {}},
        "tools": {
            "byProvider": {
                "citadel-all/citadel/luna": {
                    "profile": "minimal",
                    "deny": ["browser"],
                }
            }
        },
    }

    updated = merge_openclaw_provider(
        config,
        {"citadel-all": {"models": [{"id": "citadel/luna"}]}},
        tool_free_model_ids={"citadel/luna"},
    )

    assert updated["tools"]["byProvider"]["citadel-all/citadel/luna"] == {
        "profile": "minimal",
        "deny": ["browser", "*"],
    }


def test_per_agent_openclaw_registry_does_not_gain_tool_policy():
    updated = merge_openclaw_provider(
        {"providers": {}},
        {"citadel-all": {"models": [{"id": "citadel/luna"}]}},
        tool_free_model_ids={"citadel/luna"},
    )

    assert "tools" not in updated


def test_model_policy_excludes_path_backed_refs_but_keeps_catalog_entries():
    path_model = "enterprise-mlx//Users/enterprise/models/local-model"
    config = {
        "models": {"providers": {}},
        "agents": {"defaults": {"modelPolicy": {"allow": ["existing/model"]}}},
    }

    updated = merge_openclaw_provider(
        config,
        {
            "citadel": {"models": [{"id": path_model}]},
            "citadel-all": {"models": [{"id": "citadel/luna"}]},
        },
    )

    policy_allow = updated["agents"]["defaults"]["modelPolicy"]["allow"]
    assert policy_allow == ["existing/model", "citadel-all/citadel/luna"]
    assert f"citadel/{path_model}" in updated["agents"]["defaults"]["models"]
    assert updated["models"]["providers"]["citadel"]["models"] == [{"id": path_model}]


def test_write_target_file_and_backup_are_owner_only(tmp_path):
    config_path = tmp_path / "openclaw.json"
    config_path.write_text("old")
    os.chmod(config_path, 0o644)

    receipt = write_target_file(
        FleetTarget(id="local", kind="openclaw"),
        str(config_path),
        "new",
        str(tmp_path / "backups"),
    )

    backup_path = Path(receipt["backup_path"])
    assert config_path.read_text() == "new"
    assert backup_path.read_text() == "old"
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(backup_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(backup_path.parent.stat().st_mode) == 0o700
    assert receipt["mode"] == "0600"
    assert list(tmp_path.glob(".openclaw.json.citadel-tmp-*")) == []


def test_unchanged_sync_hardens_owner_only_mode_without_backup(tmp_path):
    records = [{
        "id": "citadel/luna",
        "provider": "openai-codex",
        "route_model": "gpt-5.6-luna",
    }]
    config_path = tmp_path / "openclaw.json"
    target = FleetTarget(id="local-openclaw", kind="openclaw", config_path=str(config_path))
    fleet = FleetSyncConfig(proxy_base_url="http://citadel.test/v1", backup_dir=tmp_path / "backups")
    blocks = openclaw_provider_blocks(
        records,
        fleet.proxy_base_url,
        headers=attribution_headers_for_target(target),
        proxy_api_key="test-secret",
    )
    current = merge_openclaw_provider(
        {"models": {"providers": {}}},
        blocks,
        tool_free_model_ids={"citadel/luna"},
    )
    config_path.write_text(render_json(current))
    os.chmod(config_path, 0o644)

    result = sync_one_target(
        target,
        records,
        fleet,
        dry_run=False,
        proxy_api_key="test-secret",
    )

    receipt = result["files"][0]
    assert result["ok"] is True
    assert receipt["changed"] is False
    assert receipt["backup_path"] is None
    assert receipt["mode_before"] == "0644"
    assert receipt["mode_after"] == "0600"
    assert receipt["mode_hardened"] is True
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    assert not (tmp_path / "backups").exists()


def test_remote_mode_hardening_uses_bounded_ssh_python_command(monkeypatch):
    observed = {}

    def fake_run(cmd, **kwargs):
        observed["cmd"] = cmd
        observed["kwargs"] = kwargs
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"mode_before": "0644", "mode_after": "0600", "mode_hardened": True}),
            stderr="",
        )

    monkeypatch.setattr("lmo.fleet_sync.subprocess.run", fake_run)

    receipt = secure_target_file_mode(
        FleetTarget(id="zora", kind="openclaw", host="mascotm3", ssh_host="mascotm3"),
        "~/.openclaw-zora/openclaw.json",
    )

    assert observed["cmd"][:6] == [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "mascotm3",
    ]
    assert "os.chmod(path, 0o600)" in observed["cmd"][-1]
    assert observed["kwargs"]["timeout"] == 30
    assert receipt["mode_after"] == "0600"


def _report(model_id: str = "fake/new-model") -> SimpleNamespace:
    return SimpleNamespace(
        endpoint_name="fake",
        endpoint_url="http://fake.test/v1",
        phases=[SimpleNamespace(name="reachability", status="ok")],
        stub_entry={"policies": {model_id: {"expose_to_openclaw": True}}},
    )


def _args(config_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        model_id="fake/new-model",
        config=str(config_path),
        endpoint=None,
        provider=None,
        probe_timeout=1.0,
        apply=True,
        yes=True,
    )


def test_model_onboard_apply_reloads_config_and_syncs_fleet(monkeypatch, tmp_path, capsys):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({
        "endpoints": [],
        "policies": {"default": {"expose_to_openclaw": True}},
        "fleet_sync": {"targets": [{"id": "ada", "kind": "openclaw", "config_path": str(tmp_path / "ada.json")}]},
    }))
    config_path.with_name("ada.json").write_text(json.dumps({"models": {"providers": {}}}))
    sync_calls = []

    def fake_apply_stub(*, config_path, stub):
        updated = json.loads(Path(config_path).read_text())
        updated["policies"]["fake/new-model"] = {"expose_to_openclaw": True}
        Path(config_path).write_text(json.dumps(updated))
        return {"applied": True, "backup_path": "config.bak", "config_path": str(config_path), "error": None}

    def fake_sync_fleet(cfg, fleet, *, dry_run, **kwargs):
        sync_calls.append((cfg, fleet, dry_run))
        return {"operation": "sync_fleet", "ok": True, "targets": [{"id": "ada", "ok": True}]}

    monkeypatch.setattr(cli, "load_config", load_config)
    monkeypatch.setattr(cli, "run_onboard", lambda *args, **kwargs: _report())
    monkeypatch.setattr(cli, "apply_stub", fake_apply_stub)
    monkeypatch.setattr(cli, "sync_fleet", fake_sync_fleet)

    assert cli.cmd_model_onboard(_args(config_path)) == 0
    output = json.loads(capsys.readouterr().out)
    assert len(sync_calls) == 1
    assert sync_calls[0][0].policies["fake/new-model"].expose_to_openclaw is True
    assert sync_calls[0][2] is False
    assert output["applied"] is True
    assert output["ok"] is True
    assert output["fleet_sync"]["ok"] is True


def test_model_onboard_apply_returns_partial_failure_after_config_apply(monkeypatch, tmp_path, capsys):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"endpoints": [], "policies": {"default": {}}, "fleet_sync": {"targets": [{"id": "scotty", "kind": "openclaw", "config_path": str(tmp_path / "scotty.json")}]}}))
    (tmp_path / "scotty.json").write_text(json.dumps({"models": {"providers": {}}}))

    monkeypatch.setattr(cli, "run_onboard", lambda *args, **kwargs: _report())
    monkeypatch.setattr(cli, "apply_stub", lambda **kwargs: {"applied": True, "backup_path": "config.bak", "config_path": str(config_path), "error": None})
    monkeypatch.setattr(cli, "sync_fleet", lambda *args, **kwargs: {"operation": "sync_fleet", "ok": False, "error": "target_failed", "targets": [{"id": "scotty", "ok": False}]})

    assert cli.cmd_model_onboard(_args(config_path)) != 0
    output = json.loads(capsys.readouterr().out)
    assert output["applied"] is True
    assert output["ok"] is False
    assert output["partial"] is True
    assert output["error"] == "fleet_sync_incomplete"
    assert output["fleet_sync"]["ok"] is False


def test_model_onboard_apply_skips_fleet_sync_when_no_targets(monkeypatch, tmp_path, capsys):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"endpoints": [], "policies": {"default": {}}, "fleet_sync": {}}))
    sync_called = False

    def fail_sync(*args, **kwargs):
        nonlocal sync_called
        sync_called = True
        raise AssertionError("sync_fleet must not run without targets")

    monkeypatch.setattr(cli, "run_onboard", lambda *args, **kwargs: _report())
    monkeypatch.setattr(cli, "apply_stub", lambda **kwargs: {"applied": True, "backup_path": "config.bak", "config_path": str(config_path), "error": None})
    monkeypatch.setattr(cli, "sync_fleet", fail_sync)

    assert cli.cmd_model_onboard(_args(config_path)) == 0
    output = json.loads(capsys.readouterr().out)
    assert sync_called is False
    assert output["ok"] is True
    assert output["fleet_sync"] == {"status": "skipped", "reason": "no_fleet_sync_targets"}


def test_sync_fleet_propagates_only_exposed_concrete_records_and_aliases(monkeypatch, tmp_path):
    hidden_backing = ModelRecord(
        id="internal/hidden", provider="internal", endpoint="http://internal.test/v1", route_model="hidden",
        configured=True, routeable=True, healthy=True, loaded=True, state="ready",
        benchmark_eligible=False, expose_to_openclaw=False,
    )
    exposed = ModelRecord(
        id="public/exposed", provider="public", endpoint="http://public.test/v1", route_model="exposed",
        configured=True, routeable=True, healthy=True, loaded=True, state="ready",
        benchmark_eligible=False, expose_to_openclaw=True,
    )
    cfg = SimpleNamespace(
        endpoints=[], policies={}, model_roots=[],
        model_aliases={"public/alias": ModelAlias(id="public/alias", target="internal/hidden", expose=True)},
    )
    captured = []
    monkeypatch.setattr("lmo.fleet_sync.discover_catalog", lambda *args: [hidden_backing, exposed])
    monkeypatch.setattr("lmo.fleet_sync.gateway_health", lambda *args: {"ok": True})
    monkeypatch.setattr(
        "lmo.fleet_sync.sync_one_target",
        lambda target, records, fleet, *, dry_run: captured.append(records) or {"id": target.id, "ok": True},
    )

    receipt = sync_fleet(
        cfg,
        FleetSyncConfig(targets=[FleetTarget(id="ada", kind="openclaw", config_path=str(tmp_path / "ada.json"))]),
        dry_run=True,
        receipt_out=tmp_path / "receipt.json",
    )

    assert receipt["ok"] is True
    assert {record["id"] for record in captured[0]} == {"public/exposed", "public/alias"}


def test_sync_one_target_noop_proves_readback_without_backup(tmp_path):
    config_path = tmp_path / "openclaw.json"
    backup_dir = tmp_path / "backups"
    records = [{"id": "fake/new-model", "provider": "fake", "route_model": "new-model", "context_window": 32768}]
    target = FleetTarget(id="ada", kind="openclaw", config_path=str(config_path))
    provider_blocks = openclaw_provider_blocks(records, "http://citadel.test/v1", headers=attribution_headers_for_target(target))
    config_path.write_text(render_json(merge_openclaw_provider({"models": {"providers": {}}}, provider_blocks)))
    before = config_path.read_text()

    result = sync_one_target(
        target,
        records,
        FleetSyncConfig(proxy_base_url="http://citadel.test/v1", backup_dir=backup_dir),
        dry_run=False,
    )

    file_receipt = result["files"][0]
    assert result["ok"] is True
    assert file_receipt["changed"] is False
    assert file_receipt["sha256_before"] == sha256_text(before)
    assert file_receipt["sha256_after"] == file_receipt["sha256_before"]
    assert file_receipt["verified"] is True
    assert file_receipt["backup_path"] is None
    assert not backup_dir.exists()
    assert config_path.read_text() == before


def test_sync_one_target_formatting_only_difference_is_semantic_noop(tmp_path):
    config_path = tmp_path / "openclaw.json"
    backup_dir = tmp_path / "backups"
    records = [{"id": "fake/new-model", "provider": "fake", "route_model": "new-model", "context_window": 32768}]
    target = FleetTarget(id="ada", kind="openclaw", config_path=str(config_path))
    provider_blocks = openclaw_provider_blocks(records, "http://citadel.test/v1", headers=attribution_headers_for_target(target))
    config = merge_openclaw_provider({"models": {"providers": {}}}, provider_blocks)
    config_path.write_text(json.dumps(config, indent=4) + "\n")
    before = config_path.read_text()

    result = sync_one_target(
        target,
        records,
        FleetSyncConfig(proxy_base_url="http://citadel.test/v1", backup_dir=backup_dir),
        dry_run=False,
    )

    file_receipt = result["files"][0]
    assert result["ok"] is True
    assert file_receipt["changed"] is False
    assert file_receipt["backup_path"] is None
    assert not backup_dir.exists()
    assert config_path.read_text() == before


def test_configured_proxy_token_is_exported_to_both_fleet_renderers_and_not_receipt(monkeypatch, tmp_path):
    token = "citadel-test-secret"
    monkeypatch.setenv("CITADEL_TEST_PROXY_TOKEN", token)
    fleet = FleetSyncConfig(
        proxy_base_url="http://citadel.test/v1",
        proxy_api_key_env="CITADEL_TEST_PROXY_TOKEN",
        backup_dir=tmp_path / "backups",
    )
    records = [{"id": "citadel/luna", "provider": "openai-codex", "route_model": "gpt-5.6-luna"}]

    openclaw_path = tmp_path / "openclaw.json"
    openclaw_path.write_text(json.dumps({"models": {"providers": {}}}))
    openclaw_result = sync_one_target(
        FleetTarget(id="ada-openclaw", kind="openclaw", config_path=str(openclaw_path)),
        records,
        fleet,
        dry_run=False,
    )
    openclaw = json.loads(openclaw_path.read_text())
    assert openclaw_result["ok"] is True
    assert openclaw["models"]["providers"]["citadel"]["apiKey"] == token
    assert openclaw["tools"]["byProvider"]["citadel/citadel/luna"] == {"deny": ["*"]}
    assert openclaw["tools"]["byProvider"]["citadel-all/citadel/luna"] == {"deny": ["*"]}
    assert token not in json.dumps(openclaw_result)

    hermes_path = tmp_path / "hermes.yaml"
    hermes_path.write_text("providers: {}\n")
    hermes_result = sync_one_target(
        FleetTarget(id="book-hermes", kind="hermes", config_path=str(hermes_path)),
        records,
        fleet,
        dry_run=False,
    )
    assert hermes_result["ok"] is True
    assert yaml.safe_load(hermes_path.read_text())["providers"]["citadel"]["api_key"] == token
    assert token not in json.dumps(hermes_result)


def test_proxy_token_is_redacted_from_target_error_receipt(monkeypatch, tmp_path):
    token = "citadel-error-secret"
    monkeypatch.setenv("CITADEL_TEST_PROXY_TOKEN", token)
    config_path = tmp_path / "openclaw.json"
    config_path.write_text(json.dumps({"models": {"providers": {}}}))

    def failing_write(*_args, **_kwargs):
        raise RuntimeError(f"simulated write failure for {token}")

    monkeypatch.setattr("lmo.fleet_sync.write_target_file", failing_write)
    result = sync_one_target(
        FleetTarget(id="ada-openclaw", kind="openclaw", config_path=str(config_path)),
        [{"id": "citadel/luna", "provider": "openai-codex", "route_model": "gpt-5.6-luna"}],
        FleetSyncConfig(
            proxy_api_key_env="CITADEL_TEST_PROXY_TOKEN",
            backup_dir=tmp_path / "backups",
        ),
        dry_run=False,
    )
    assert result["ok"] is False
    assert token not in json.dumps(result)
    assert "[REDACTED]" in result["error"]


def test_configured_proxy_token_missing_fails_closed_without_modifying_target(monkeypatch, tmp_path):
    monkeypatch.delenv("CITADEL_MISSING_PROXY_TOKEN", raising=False)
    config_path = tmp_path / "openclaw.json"
    before = json.dumps({"models": {"providers": {"existing": {"apiKey": "keep"}}}})
    config_path.write_text(before)
    result = sync_one_target(
        FleetTarget(id="ada-openclaw", kind="openclaw", config_path=str(config_path)),
        [{"id": "citadel/luna", "provider": "openai-codex", "route_model": "gpt-5.6-luna"}],
        FleetSyncConfig(
            proxy_api_key_env="CITADEL_MISSING_PROXY_TOKEN",
            backup_dir=tmp_path / "backups",
        ),
        dry_run=False,
    )
    assert result["ok"] is False
    assert result["error"] == "RuntimeError: fleet_sync.proxy_api_key_env_missing"
    assert config_path.read_text() == before
    assert "citadel-local" not in config_path.read_text()


def test_sync_fleet_missing_proxy_token_writes_only_safe_failure_receipt(monkeypatch, tmp_path):
    monkeypatch.delenv("CITADEL_MISSING_PROXY_TOKEN", raising=False)
    cfg = SimpleNamespace(endpoints=[], policies={}, model_roots=[], model_aliases={})
    monkeypatch.setattr("lmo.fleet_sync.discover_catalog", lambda *args: [])
    monkeypatch.setattr("lmo.fleet_sync.gateway_health", lambda *args: {"ok": True})
    receipt = sync_fleet(
        cfg,
        FleetSyncConfig(
            proxy_api_key_env="CITADEL_MISSING_PROXY_TOKEN",
            targets=[FleetTarget(id="ada", kind="openclaw", config_path=str(tmp_path / "ada.json"))],
        ),
        dry_run=False,
        receipt_out=tmp_path / "receipt.json",
    )
    assert receipt["ok"] is False
    assert receipt["error"] == "fleet_sync.proxy_api_key_env_missing"
    assert "citadel-local" not in json.dumps(receipt)
    assert "CITADEL_MISSING_PROXY_TOKEN" not in json.dumps(receipt)


def test_unconfigured_proxy_preserves_legacy_placeholder():
    records = [{"id": "citadel/luna", "provider": "openai-codex", "route_model": "gpt-5.6-luna"}]
    assert openclaw_provider_blocks(records, "http://citadel.test/v1")["citadel"]["apiKey"] == "citadel-local"
    assert hermes_provider_block(records, "http://citadel.test/v1")["api_key"] == "citadel-local"


def test_fleet_sync_config_validates_proxy_api_key_env_name():
    assert parse_fleet_sync_config({"proxy_api_key_env": "CITADEL_PROXY_API_KEY"}).proxy_api_key_env == "CITADEL_PROXY_API_KEY"
    for invalid in ("", "contains-dash", "1STARTS_WITH_DIGIT", "x" * 129):
        try:
            parse_fleet_sync_config({"proxy_api_key_env": invalid})
        except ValueError as exc:
            assert "proxy_api_key_env" in str(exc)
        else:
            raise AssertionError(f"accepted invalid proxy_api_key_env: {invalid!r}")


def test_enabled_codex_routes_expand_exposed_aliases_without_direct_canonical_export(monkeypatch, tmp_path):
    routes = {
        "openai-codex/gpt-5.6-luna": CodexModelRoute(
            id="openai-codex/gpt-5.6-luna",
            provider="openai-codex",
            upstream_model="gpt-5.6-luna",
            account_pool="henry-codex",
            failure_domain="openai-codex-service",
        ),
        "openai-codex/gpt-5.6-sol": CodexModelRoute(
            id="openai-codex/gpt-5.6-sol",
            provider="openai-codex",
            upstream_model="gpt-5.6-sol",
            account_pool="henry-codex",
            failure_domain="openai-codex-service",
        ),
    }
    cfg = SimpleNamespace(
        endpoints=[],
        policies={},
        model_roots=[],
        openai_codex=SimpleNamespace(
            enabled=True,
            models=routes,
            profiles={
                "henry-codex-primary": SimpleNamespace(
                    enabled=True,
                    containment_verified=True,
                    authorization_group="henry-codex",
                ),
            },
            account_pools={
                "henry-codex": SimpleNamespace(
                    enabled=True,
                    authorization_group="henry-codex",
                    profiles=("henry-codex-primary",),
                ),
            },
        ),
        model_aliases={
            "citadel/luna": ModelAlias("citadel/luna", "openai-codex/gpt-5.6-luna", expose=True),
            "citadel/sol": ModelAlias("citadel/sol", "openai-codex/gpt-5.6-sol", expose=True),
        },
    )
    captured = []
    monkeypatch.setattr("lmo.fleet_sync.discover_catalog", lambda *args: [])
    monkeypatch.setattr("lmo.fleet_sync.gateway_health", lambda *args: {"ok": True})
    monkeypatch.setattr(
        "lmo.fleet_sync.sync_one_target",
        lambda target, records, fleet, *, dry_run, **kwargs: captured.append(records) or {"id": target.id, "ok": True},
    )

    receipt = sync_fleet(
        cfg,
        FleetSyncConfig(targets=[FleetTarget(id="ada", kind="openclaw", config_path=str(tmp_path / "ada.json"))]),
        dry_run=True,
        receipt_out=tmp_path / "receipt.json",
    )

    assert receipt["ok"] is True
    assert {record["id"] for record in captured[0]} == {"citadel/luna", "citadel/sol"}
    assert {record["alias_target"] for record in captured[0]} == set(routes)


def _codex_route_config(*, pool_enabled=True, profile_ids=("profile-1",), profiles=None):
    route = CodexModelRoute(
        id="openai-codex/gpt-5.6-luna",
        provider="openai-codex",
        upstream_model="gpt-5.6-luna",
        account_pool="pool-1",
        failure_domain="openai-codex-service",
    )
    return SimpleNamespace(
        openai_codex=SimpleNamespace(
            enabled=True,
            models={route.id: route},
            profiles=profiles if profiles is not None else {
                "profile-1": SimpleNamespace(
                    enabled=True,
                    containment_verified=True,
                    authorization_group="group-1",
                ),
            },
            account_pools={
                "pool-1": SimpleNamespace(
                    enabled=pool_enabled,
                    authorization_group="group-1",
                    profiles=profile_ids,
                ),
            },
        ),
    )


def test_codex_routes_skip_disabled_account_pool():
    assert codex_route_records_from_config(_codex_route_config(pool_enabled=False)) == []


def test_codex_routes_skip_missing_profile():
    assert codex_route_records_from_config(_codex_route_config(profile_ids=("missing",))) == []


def test_codex_routes_skip_disabled_or_unverified_profile():
    for profile in (
        SimpleNamespace(enabled=False, containment_verified=True, authorization_group="group-1"),
        SimpleNamespace(enabled=True, containment_verified=False, authorization_group="group-1"),
        SimpleNamespace(enabled=True, containment_verified=True, authorization_group="other-group"),
    ):
        cfg = _codex_route_config(profiles={"profile-1": profile})
        assert codex_route_records_from_config(cfg) == []


def test_sync_one_target_rejects_partial_readback_even_with_citadel_markers(monkeypatch, tmp_path):
    config_path = tmp_path / "openclaw.json"
    records = [{"id": "fake/new-model", "provider": "fake", "route_model": "new-model", "context_window": 32768}]
    target = FleetTarget(id="ada", kind="openclaw", config_path=str(config_path))
    provider_blocks = openclaw_provider_blocks(records, "http://citadel.test/v1", headers=attribution_headers_for_target(target))
    original_text = render_json(merge_openclaw_provider({"models": {"providers": {}}}, provider_blocks))
    config_path.write_text(original_text)
    reads = 0

    def stale_readback(*_args):
        nonlocal reads
        reads += 1
        if reads == 1:
            return original_text
        return json.dumps({"provider": "citadel", "baseUrl": "http://citadel.test/v1"})

    monkeypatch.setattr("lmo.fleet_sync.read_target_file", stale_readback)
    result = sync_one_target(
        target,
        records,
        FleetSyncConfig(proxy_base_url="http://citadel.test/v1", backup_dir=tmp_path / "backups"),
        dry_run=False,
    )

    file_receipt = result["files"][0]
    assert result["ok"] is False
    assert file_receipt["verified"] is False


def test_fleet_sync_launchagent_watches_config_retries_and_keeps_daily_backstop():
    plist_path = Path(__file__).parents[1] / "packaging/launchd/ai.enterprise.citadel.fleet-sync.plist"
    plist = plistlib.loads(plist_path.read_bytes())

    assert plist["WatchPaths"] == [
        "/Users/enterprise/Services/Citadel/app/config/enterprise.example.json"
    ]
    assert 300 <= plist["StartInterval"] <= 900
    assert plist["StartCalendarInterval"] == {"Hour": 4, "Minute": 20}
