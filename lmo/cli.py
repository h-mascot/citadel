from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import time
import urllib.request

from .auth import AuthCache
from .catalog import discover_catalog
from .config import load_config
from .fleet_sync import (
    merge_openclaw_provider,
    openclaw_model_block,
    openclaw_provider_block,
    parse_fleet_sync_config,
    sync_fleet,
)
from .ram import evaluate_ram_gate, macos_memory_status
from .residency import ensure_ready, health_check, records_in_unload_scope, unload_record, warm_model
from .server import create_server
from .state import StateStore


def _sha256(path: Path | None) -> str | None:
    if not path or not path.exists():
        return None
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_receipt(path: Path | None, receipt: dict) -> None:
    if not path:
        return
    path.expanduser().parent.mkdir(parents=True, exist_ok=True)
    path.expanduser().write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")


def _gateway_smoke(url: str | None, timeout: float) -> dict:
    if not url:
        return {"configured": False, "ok": None}
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read(2000).decode("utf-8", "ignore")
            return {"configured": True, "ok": 200 <= r.status < 500, "status": r.status, "body_preview": body[:500]}
    except Exception as exc:  # noqa: BLE001 - operator receipt
        return {"configured": True, "ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _merge_openclaw_provider(config: dict, provider_block: dict) -> dict:
    return merge_openclaw_provider(config, provider_block)


def _backup_path(config_path: Path, backup_dir: Path | None) -> Path:
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    target_dir = backup_dir.expanduser() if backup_dir else config_path.parent
    target_dir.mkdir(parents=True, exist_ok=True)
    return target_dir / f"{config_path.name}.{ts}.{os.getpid()}.bak"


def _openclaw_model_block(record: dict) -> dict:
    return openclaw_model_block(record)


def cmd_catalog(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    cache = AuthCache()
    records = discover_catalog(cfg.endpoints, cfg.policies, cfg.model_roots, cache)
    if args.save:
        store = StateStore(cfg.state_path)
        store.save_catalog(records)
        store.close()
    payload = {"data": [r.to_dict() for r in records], "auth_cache_stats": cache.stats()}
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    store = StateStore(cfg.state_path)
    memory = macos_memory_status()
    payload = {
        "ok": True,
        "state_path": str(cfg.state_path),
        "catalog": store.load_catalog(),
        "active_lease": store.active_lease(),
        "memory": memory,
        "ram_gate": evaluate_ram_gate(memory, cfg.ram_gate),
        "recent_events": store.recent_events(20),
    }
    print(json.dumps(payload, indent=2, sort_keys=True))
    store.close()
    return 0


def cmd_who(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    store = StateStore(cfg.state_path)
    payload = store.usage_summary(recent_seconds=args.recent_seconds, limit=args.limit)
    print(json.dumps(payload, indent=2, sort_keys=True))
    store.close()
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    store = StateStore(cfg.state_path)
    srv = create_server(args.host, args.port, cfg, store, verbose=args.verbose)
    print(json.dumps({"ok": True, "listen": f"http://{args.host}:{args.port}", "state_path": str(cfg.state_path)}), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        store.close()
    return 0


def cmd_lease(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    store = StateStore(cfg.state_path)
    if args.lease_cmd == "acquire":
        result = store.acquire_lease(args.holder, args.model_id, args.ttl_seconds)
    else:
        result = store.release_lease(args.lease_id)
    print(json.dumps(result, indent=2, sort_keys=True))
    store.close()
    return 0 if result.get("ok") else 1


def cmd_model(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    store = StateStore(cfg.state_path)
    records = discover_catalog(cfg.endpoints, cfg.policies, cfg.model_roots)
    store.save_catalog(records)
    record = next((r.to_dict() for r in records if r.id == args.model_id or r.route_model == args.model_id), None)
    if not record:
        print(json.dumps({"ok": False, "error": "model_not_found", "model": args.model_id}, indent=2, sort_keys=True))
        store.close()
        return 1
    policy = cfg.policies.get(record["id"]) or cfg.policies.get(record["provider"]) or cfg.policies["default"]
    if args.model_cmd == "load":
        result = ensure_ready(record, policy)
        if result.get("ok"):
            store.update_model_payload(record["id"], healthy=True, loaded=True, state="ready", error=None, last_load_result=result)
    elif args.model_cmd == "unload":
        result = unload_record(record, policy, reason="manual")
        if result.get("ok"):
            for scoped_record in records_in_unload_scope(store.load_catalog(), record, policy):
                store.update_model_payload(scoped_record["id"], healthy=False, loaded=False, state="cold", error=None, last_unload_reason="manual", last_unload_result=result)
    elif args.model_cmd == "probe":
        result = health_check(record["endpoint"], record["route_model"], provider=record.get("provider"), timeout=policy.health_timeout_seconds)
        store.update_model_payload(record["id"], healthy=bool(result.get("ok")), loaded=bool(result.get("ok")), state="ready" if result.get("ok") else "cold", last_probe=result)
    else:
        result = warm_model(record["endpoint"], record["route_model"], policy.warmup_prompt, timeout=policy.warmup_timeout_seconds, provider=record.get("provider"), keep_alive=policy.ollama_keep_alive)
    store.record_event(f"cli_model_{args.model_cmd}", {"model_id": record["id"], "result": result})
    print(json.dumps({"ok": bool(result.get("ok")), "model_id": record["id"], "result": result}, indent=2, sort_keys=True))
    store.close()
    return 0 if result.get("ok") else 1


def cmd_sync_openclaw(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    cache = AuthCache()
    records = discover_catalog(cfg.endpoints, cfg.policies, cfg.model_roots, cache)
    exposed = [r.to_dict() for r in records if r.expose_to_openclaw and r.routeable]
    config_path = Path(args.openclaw_config or cfg.openclaw_config_path or "").expanduser() if (args.openclaw_config or cfg.openclaw_config_path) else None
    provider_block = openclaw_provider_block(exposed, args.proxy_base_url)
    provider_block_bytes = json.dumps(provider_block, indent=2, sort_keys=True).encode() + b"\n"
    receipt: dict[str, Any] = {
        "operation": "sync_openclaw",
        "dry_run": args.dry_run,
        "applied": False,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "openclaw_config_path": str(config_path) if config_path else None,
        "openclaw_config_sha256_before": _sha256(config_path),
        "openclaw_config_sha256_after": None,
        "backup_path": None,
        "backup_sha256": None,
        "would_expose_count": len(exposed),
        "would_expose": exposed,
        "provider_block": provider_block,
        "provider_block_sha256": _sha256_bytes(provider_block_bytes),
        "auth_cache_stats": cache.stats(),
        "gateway_smoke": _gateway_smoke(args.gateway_smoke_url, args.gateway_smoke_timeout),
        "rollback": "dry-run only: no files changed" if args.dry_run else None,
    }
    receipt_path = Path(args.receipt_out) if args.receipt_out else None
    if args.dry_run:
        _write_receipt(receipt_path, receipt)
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 0

    if not config_path:
        receipt["error"] = "openclaw_config_required_for_apply"
        receipt["rollback"] = "no files changed"
        _write_receipt(receipt_path, receipt)
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 2
    if not config_path.exists():
        receipt["error"] = "openclaw_config_not_found"
        receipt["rollback"] = "no files changed"
        _write_receipt(receipt_path, receipt)
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 2
    if receipt["gateway_smoke"].get("ok") is not True:
        receipt["error"] = "gateway_smoke_failed_before_apply"
        receipt["rollback"] = "no files changed"
        _write_receipt(receipt_path, receipt)
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 2
    if len(exposed) == 0:
        receipt["error"] = "no_routeable_openclaw_exposed_models"
        receipt["rollback"] = "no files changed"
        _write_receipt(receipt_path, receipt)
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 2

    backup = _backup_path(config_path, Path(args.backup_dir) if args.backup_dir else None)
    tmp_path = config_path.with_name(f".{config_path.name}.lmo-tmp-{os.getpid()}")
    try:
        original = json.loads(config_path.read_text())
        updated = _merge_openclaw_provider(original, provider_block)
        rendered = json.dumps(updated, indent=2, sort_keys=True).encode() + b"\n"
        shutil.copy2(config_path, backup)
        receipt["backup_path"] = str(backup)
        receipt["backup_sha256"] = _sha256(backup)
        tmp_path.write_bytes(rendered)
        os.replace(tmp_path, config_path)
        receipt["openclaw_config_sha256_after"] = _sha256(config_path)
        receipt["gateway_smoke_after"] = _gateway_smoke(args.gateway_smoke_url, args.gateway_smoke_timeout)
        if receipt["gateway_smoke_after"].get("ok") is not True:
            shutil.copy2(backup, config_path)
            receipt["applied"] = False
            receipt["error"] = "gateway_smoke_failed_after_apply_rolled_back"
            receipt["rollback"] = "restored backup after failed post-apply gateway smoke"
            receipt["openclaw_config_sha256_after_rollback"] = _sha256(config_path)
            _write_receipt(receipt_path, receipt)
            print(json.dumps(receipt, indent=2, sort_keys=True))
            return 3
        receipt["applied"] = True
        receipt["rollback"] = f"restore {backup} to {config_path} if operator rollback is needed"
        _write_receipt(receipt_path, receipt)
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 0
    except Exception as exc:  # noqa: BLE001 - receipt must include operator diagnostics
        if tmp_path.exists():
            tmp_path.unlink()
        receipt["error"] = f"{type(exc).__name__}: {exc}"
        receipt["rollback"] = "no file replacement completed" if not backup.exists() else f"backup available at {backup}"
        _write_receipt(receipt_path, receipt)
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 2


def cmd_smoke(args: argparse.Namespace) -> int:
    """Lightweight liveness check for the local Citadel gateway.

    Resolves the running service's auth-cache stats too, so an operator running
    `citadel smoke` twice in a row can see cache hits when `--include-auth-stats`
    is set and the local Citadel is reachable on its admin/status endpoint.
    """
    from .fleet_sync import gateway_health  # local import to avoid cycle at module load
    root = args.base_url.rstrip("/")
    health = gateway_health(root + "/v1/models", args.timeout)
    result: dict[str, Any] = {"base_url": root, "models": health, "auth_cache_stats": None}
    if args.include_auth_stats:
        status = gateway_health(root + "/admin/status", args.timeout)
        result["auth_cache_stats"] = status.get("body", {}).get("auth_cache_stats") if isinstance(status.get("body"), dict) else None
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if health.get("ok") else 1


def cmd_sync_fleet(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    fleet = parse_fleet_sync_config(cfg.fleet_sync)
    if args.proxy_base_url:
        fleet = parse_fleet_sync_config({**cfg.fleet_sync, "proxy_base_url": args.proxy_base_url})
    receipt_path = Path(args.receipt_out).expanduser() if args.receipt_out else None
    cache = AuthCache()
    receipt = sync_fleet(cfg, fleet, dry_run=args.dry_run, receipt_out=receipt_path, auth_cache=cache)
    print(json.dumps(receipt, indent=2, sort_keys=True))
    return 0 if receipt.get("ok") else 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="citadel")
    p.add_argument("--config", default="config/enterprise.example.json")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("catalog")
    c.add_argument("--save", action="store_true")
    c.set_defaults(func=cmd_catalog)
    st = sub.add_parser("status")
    st.set_defaults(func=cmd_status)
    who = sub.add_parser("who")
    who.add_argument("--recent-seconds", type=float, default=300.0)
    who.add_argument("--limit", type=int, default=100)
    who.set_defaults(func=cmd_who)
    s = sub.add_parser("serve")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=18100)
    s.add_argument("--verbose", action="store_true")
    s.set_defaults(func=cmd_serve)
    m = sub.add_parser("model")
    m.add_argument("model_id")
    msub = m.add_subparsers(dest="model_cmd", required=True)
    for name in ("load", "unload", "warm", "probe"):
        mm = msub.add_parser(name)
        mm.set_defaults(func=cmd_model)
    l = sub.add_parser("lease")
    lsub = l.add_subparsers(dest="lease_cmd", required=True)
    la = lsub.add_parser("acquire")
    la.add_argument("--holder", required=True)
    la.add_argument("--model-id")
    la.add_argument("--ttl-seconds", type=int, default=3600)
    la.set_defaults(func=cmd_lease)
    lr = lsub.add_parser("release")
    lr.add_argument("--lease-id", required=True)
    lr.set_defaults(func=cmd_lease)
    sync = sub.add_parser("sync-openclaw")
    sync.add_argument("--dry-run", action=argparse.BooleanOptionalAction, default=True)
    sync.add_argument("--openclaw-config")
    sync.add_argument("--proxy-base-url", default="http://127.0.0.1:18100/v1")
    sync.add_argument("--gateway-smoke-url")
    sync.add_argument("--gateway-smoke-timeout", type=float, default=5.0)
    sync.add_argument("--receipt-out")
    sync.add_argument("--backup-dir")
    sync.set_defaults(func=cmd_sync_openclaw)
    smoke = sub.add_parser("smoke")
    smoke.add_argument("--base-url", default="http://127.0.0.1:18100")
    smoke.add_argument("--timeout", type=float, default=5.0)
    smoke.add_argument("--include-auth-stats", action="store_true", help="Fetch /admin/status and report auth_cache_stats if present")
    smoke.set_defaults(func=cmd_smoke)
    fleet = sub.add_parser("sync-fleet")
    fleet.add_argument("--dry-run", action=argparse.BooleanOptionalAction, default=True)
    fleet.add_argument("--proxy-base-url")
    fleet.add_argument("--receipt-out")
    fleet.set_defaults(func=cmd_sync_fleet)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
