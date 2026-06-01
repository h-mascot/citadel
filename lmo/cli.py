from __future__ import annotations

import argparse
import json
import sys

from .catalog import discover_catalog
from .config import load_config
from .server import create_server
from .state import StateStore


def cmd_catalog(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    records = discover_catalog(cfg.endpoints, cfg.policies)
    if args.save:
        store = StateStore(cfg.state_path)
        store.save_catalog(records)
        store.close()
    print(json.dumps({"data": [r.to_dict() for r in records]}, indent=2, sort_keys=True))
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


def cmd_sync_openclaw(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    records = discover_catalog(cfg.endpoints, cfg.policies)
    exposed = [r.to_dict() for r in records if r.expose_to_openclaw and r.routeable]
    report = {"dry_run": args.dry_run, "would_expose": exposed, "count": len(exposed)}
    if not args.dry_run:
        report["error"] = "apply mode is intentionally not implemented until backup+hash+gateway-smoke gates exist"
        print(json.dumps(report, indent=2, sort_keys=True))
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="lmo")
    p.add_argument("--config", default="config/enterprise.example.json")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("catalog")
    c.add_argument("--save", action="store_true")
    c.set_defaults(func=cmd_catalog)
    s = sub.add_parser("serve")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=18100)
    s.add_argument("--verbose", action="store_true")
    s.set_defaults(func=cmd_serve)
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
    sync.add_argument("--dry-run", action="store_true", default=True)
    sync.set_defaults(func=cmd_sync_openclaw)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
