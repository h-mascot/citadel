from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
import time
import urllib.request

from .catalog import discover_catalog
from .config import load_config
from .residency import ensure_ready, unload_model, warm_model
from .server import create_server
from .state import StateStore


def _sha256(path: Path) -> str | None:
    if not path or not path.exists():
        return None
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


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


def cmd_catalog(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    records = discover_catalog(cfg.endpoints, cfg.policies)
    if args.save:
        store = StateStore(cfg.state_path)
        store.save_catalog(records)
        store.close()
    print(json.dumps({"data": [r.to_dict() for r in records]}, indent=2, sort_keys=True))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    store = StateStore(cfg.state_path)
    payload = {"ok": True, "state_path": str(cfg.state_path), "catalog": store.load_catalog(), "active_lease": store.active_lease()}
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
    records = discover_catalog(cfg.endpoints, cfg.policies)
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
            store.update_model_payload(record["id"], healthy=True, loaded=True, state="ready", error=None)
    elif args.model_cmd == "unload":
        result = unload_model(policy)
        if result.get("ok"):
            store.update_model_payload(record["id"], healthy=False, loaded=False, state="cold", error=None)
    else:
        result = warm_model(record["endpoint"], record["route_model"], policy.warmup_prompt, timeout=policy.warmup_timeout_seconds)
    store.record_event(f"cli_model_{args.model_cmd}", {"model_id": record["id"], "result": result})
    print(json.dumps({"ok": bool(result.get("ok")), "model_id": record["id"], "result": result}, indent=2, sort_keys=True))
    store.close()
    return 0 if result.get("ok") else 1


def cmd_sync_openclaw(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    records = discover_catalog(cfg.endpoints, cfg.policies)
    exposed = [r.to_dict() for r in records if r.expose_to_openclaw and r.routeable]
    config_path = Path(args.openclaw_config or cfg.openclaw_config_path or "").expanduser() if (args.openclaw_config or cfg.openclaw_config_path) else None
    provider_block = {
        "id": "enterprise-local-model-orchestrator",
        "name": "Enterprise Local Model Orchestrator",
        "baseUrl": args.proxy_base_url,
        "apiKey": "***",
        "allowPrivateNetwork": True,
        "models": [r["id"] for r in exposed],
    }
    receipt = {
        "operation": "sync_openclaw",
        "dry_run": args.dry_run,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "openclaw_config_path": str(config_path) if config_path else None,
        "openclaw_config_sha256_before": _sha256(config_path) if config_path else None,
        "would_expose_count": len(exposed),
        "would_expose": exposed,
        "provider_block": provider_block,
        "gateway_smoke": _gateway_smoke(args.gateway_smoke_url, args.gateway_smoke_timeout),
        "rollback": "dry-run only: no files changed" if args.dry_run else "apply mode blocked by this build; rerun dry-run and review backup/hash gate first",
    }
    _write_receipt(Path(args.receipt_out) if args.receipt_out else None, receipt)
    if not args.dry_run:
        receipt["error"] = "apply mode is intentionally blocked until live OpenClaw schema is confirmed and backup+hash+gateway restart gates are approved"
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 2
    print(json.dumps(receipt, indent=2, sort_keys=True))
    return 0


def cmd_smoke(args: argparse.Namespace) -> int:
    root = args.base_url.rstrip("/")
    result = {"base_url": root, "models": _gateway_smoke(root + "/v1/models", args.timeout)}
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["models"].get("ok") else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="lmo")
    p.add_argument("--config", default="config/enterprise.example.json")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("catalog")
    c.add_argument("--save", action="store_true")
    c.set_defaults(func=cmd_catalog)
    st = sub.add_parser("status")
    st.set_defaults(func=cmd_status)
    s = sub.add_parser("serve")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=18100)
    s.add_argument("--verbose", action="store_true")
    s.set_defaults(func=cmd_serve)
    m = sub.add_parser("model")
    m.add_argument("model_id")
    msub = m.add_subparsers(dest="model_cmd", required=True)
    for name in ("load", "unload", "warm"):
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
    sync.set_defaults(func=cmd_sync_openclaw)
    smoke = sub.add_parser("smoke")
    smoke.add_argument("--base-url", default="http://127.0.0.1:18100")
    smoke.add_argument("--timeout", type=float, default=5.0)
    smoke.set_defaults(func=cmd_smoke)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
