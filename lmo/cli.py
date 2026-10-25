from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import time
from typing import Any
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
from .residency import ensure_ready_in_scope, health_check, records_in_unload_scope, unload_record, warm_model
from .onboard import OnboardEndpointError, apply_stub, render_human_report, run_onboard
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
        srv.server_close()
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
        result = ensure_ready_in_scope(store, record, policy)
        if result.get("ok"):
            store.update_model_payload(record["id"], healthy=True, loaded=True, state="ready", error=None, last_load_result=result)
    elif args.model_cmd == "unload":
        result = unload_record(record, policy, reason="manual")
        if result.get("ok"):
            for scoped_record in records_in_unload_scope(store.load_catalog(), record, policy):
                store.update_model_payload(scoped_record["id"], healthy=False, loaded=False, state="cold", error=None, last_unload_reason="manual", last_unload_result=result, unload_failure_count=0, unload_retry_at=0.0)
    elif args.model_cmd == "probe":
        result = health_check(record["endpoint"], record["route_model"], provider=record.get("provider"), timeout=policy.health_timeout_seconds)
        store.update_model_payload(record["id"], healthy=bool(result.get("ok")), loaded=bool(result.get("ok")), state="ready" if result.get("ok") else "cold", last_probe=result)
    else:
        result = warm_model(
            record["endpoint"],
            record["route_model"],
            policy.warmup_prompt,
            timeout=policy.warmup_timeout_seconds,
            provider=record.get("provider"),
            keep_alive=policy.ollama_keep_alive,
            extra_params=policy.warmup_params,
        )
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


def cmd_model_onboard(args: argparse.Namespace) -> int:
    """Structured discovery + config-stub generator for a new model.

    See ``lmo/onboard.py`` for the per-phase contract. Behaviour:

    * Default (no ``--apply``): print the proposed stub and exit 0.
    * ``--apply`` alone: ask ``y/N`` on a tty, exit 1 on EOF.
    * ``--apply --yes``: write the stub to ``args.config`` atomically,
      preserving ``<config>.bak-<UTC-ts>`` and recording the receive.

    The live config is never modified unless **both** flags are set.
    """
    model_id = getattr(args, "model_id", None)
    if not model_id:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "model_id_required",
                    "hint": "pass the model id as the first positional, e.g. `model onboard gpt-5.5`",
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 2
    cfg = load_config(args.config)
    try:
        report = run_onboard(
            cfg,
            model_id,
            endpoint_override=args.endpoint,
            provider_hint=args.provider,
            probe_timeout_seconds=args.probe_timeout,
        )
    except OnboardEndpointError as exc:
        print(json.dumps({"ok": False, "error": "endpoint_unresolvable", "reason": str(exc), "model": model_id}, indent=2, sort_keys=True))
        return 2

    # Phase A failure is a hard error: we couldn't reach the upstream. Print
    # the partial report (so the operator still sees the structured trace) but
    # ALSO emit a clean JSON error and exit non-zero. A user running this in
    # automation should not assume success on a network failure.
    phase_a = next((p for p in report.phases if p.name == "reachability"), None)
    if phase_a is not None and phase_a.status == "unreachable":
        sys.stdout.write(render_human_report(report))
        sys.stdout.flush()
        print(json.dumps({
            "ok": False,
            "error": "endpoint_unreachable",
            "model": model_id,
            "endpoint": report.endpoint_url,
            "details": phase_a.details,
            "phases_summary": {p.name: p.status for p in report.phases},
        }, indent=2, sort_keys=True), file=sys.stderr)
        return 1

    if not args.apply:
        sys.stdout.write(render_human_report(report))
        sys.stdout.flush()
        return 0

    apply_yes = bool(args.yes)

    def _confirm() -> bool:
        if not sys.stdin.isatty():
            return False
        try:
            sys.stdout.write("Apply proposed config entry to {} ? [y/N] ".format(args.config))
            sys.stdout.flush()
            answer = sys.stdin.readline().strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        return answer in ("y", "yes")

    confirmed = apply_yes or _confirm()
    if not confirmed:
        sys.stdout.write(render_human_report(report))
        sys.stdout.flush()
        print(json.dumps({
            "ok": False,
            "error": "apply_requires_yes_flag_or_tty_confirm",
            "model": model_id,
            "endpoint": report.endpoint_url,
            "hint": "re-run with --apply --yes to commit, or pipe `y` to stdin from a tty.",
        }, indent=2, sort_keys=True), file=sys.stderr)
        return 1

    receipt = apply_stub(
        config_path=args.config,
        stub=report.stub_entry,
    )
    receipt_record = {
        "operation": "model_onboard",
        "model_id": model_id,
        "endpoint_name": report.endpoint_name,
        "endpoint_url": report.endpoint_url,
        "phases": [{"name": p.name, "status": p.status} for p in report.phases],
        "applied": receipt.get("applied", False),
        "applied_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "backup_path": receipt.get("backup_path"),
        "config_path": receipt.get("config_path"),
        "error": receipt.get("error"),
        "ok": bool(receipt.get("applied")),
    }
    if receipt.get("applied"):
        try:
            applied_cfg = load_config(args.config)
            fleet = parse_fleet_sync_config(applied_cfg.fleet_sync)
            if not fleet.targets:
                receipt_record["fleet_sync"] = {
                    "status": "skipped",
                    "reason": "no_fleet_sync_targets",
                }
            else:
                try:
                    fleet_receipt = sync_fleet(
                        applied_cfg,
                        fleet,
                        dry_run=False,
                        auth_cache=AuthCache(),
                    )
                except Exception as exc:  # noqa: BLE001 - preserve partial apply receipt
                    fleet_receipt = {
                        "operation": "sync_fleet",
                        "ok": False,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                receipt_record["fleet_sync"] = fleet_receipt
                if fleet_receipt.get("ok") is not True:
                    receipt_record["ok"] = False
                    receipt_record["partial"] = True
                    receipt_record["error"] = "fleet_sync_incomplete"
        except Exception as exc:  # noqa: BLE001 - preserve partial apply receipt
            receipt_record.update({
                "ok": False,
                "partial": True,
                "error": "fleet_sync_incomplete",
                "fleet_sync": {
                    "status": "failed",
                    "reason": "config_reload_failed",
                    "error": f"{type(exc).__name__}: {exc}",
                },
            })
    print(json.dumps(receipt_record, indent=2, sort_keys=True))
    return 0 if receipt_record["ok"] else 1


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


def _pool_registry(cfg: Any):
    from .credential_pool import CredentialPoolRegistry

    return CredentialPoolRegistry(cfg.credential_pools)


def _pool_account(cfg: Any, pool_id: str, account_id: str):
    registry = _pool_registry(cfg)
    pool = registry.get(pool_id)
    if pool is None:
        raise SystemExit(f"unknown or disabled credential pool: {pool_id!r} (configured: {sorted(cfg.credential_pools)})")
    account = pool.get(account_id)
    if account is None:
        raise SystemExit(f"unknown account {account_id!r} in pool {pool_id!r} (configured: {[a.account_id for a in pool.accounts]})")
    return pool, account


def cmd_pool_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    registry = _pool_registry(cfg)
    snapshot = registry.snapshot()
    if args.pool_id:
        if args.pool_id not in snapshot:
            raise SystemExit(f"unknown or disabled credential pool: {args.pool_id!r}")
        snapshot = {args.pool_id: snapshot[args.pool_id]}
    endpoints = {
        pool_id: [e.name for e in cfg.endpoints if e.credential_pool == pool_id]
        for pool_id in snapshot
    }
    print(json.dumps({"ok": True, "pools": snapshot, "endpoints": endpoints}, indent=2, sort_keys=True))
    return 0


def cmd_pool_login(args: argparse.Namespace) -> int:
    from .credential_pool import CredentialError, OAuth2RefreshResolver

    cfg = load_config(args.config)
    pool, account = _pool_account(cfg, args.pool_id, args.account_id)
    resolver = account.resolver
    if not isinstance(resolver, OAuth2RefreshResolver):
        raise SystemExit(f"account {args.account_id!r} uses source kind {account.config.source.kind!r}; only oauth2_refresh_token accounts can log in")

    def prompt(url: str, code: str, interval: float) -> None:
        print(f"Open {url}", file=sys.stderr)
        print(f"Enter code: {code}", file=sys.stderr)
        print(f"Waiting for authorization (polling every {interval:.0f}s)...", file=sys.stderr)

    try:
        resolver.device_login(prompt=prompt, deadline_seconds=args.timeout)
    except CredentialError as exc:
        print(json.dumps({"ok": False, "pool": pool.pool_id, "account": account.account_id, "error": str(exc)}))
        return 2
    print(json.dumps({"ok": True, "pool": pool.pool_id, "account": account.account_id, "store": str(resolver.store_path), **resolver.describe()}, indent=2, sort_keys=True))
    return 0


def cmd_pool_import(args: argparse.Namespace) -> int:
    """Import an existing token set into a pool account's store.

    Accepts either a Citadel-shaped JSON file (``access_token``,
    ``refresh_token``, ``expires_at``) or a pi-grok-cli ``accounts.json``
    (``--pi-label`` selects the account). The source file is never modified.
    Note that a refresh token shared with another client will stop working
    for one of them if the provider rotates refresh tokens; prefer
    ``pool login`` for a dedicated Citadel enrolment.
    """
    from .credential_pool import CredentialError, OAuth2RefreshResolver

    cfg = load_config(args.config)
    pool, account = _pool_account(cfg, args.pool_id, args.account_id)
    resolver = account.resolver
    if not isinstance(resolver, OAuth2RefreshResolver):
        raise SystemExit(f"account {args.account_id!r} uses source kind {account.config.source.kind!r}; only oauth2_refresh_token accounts have a token store")
    source = Path(args.source).expanduser()
    payload = json.loads(source.read_text(encoding="utf-8"))
    if args.pi_label:
        accounts = payload.get("accounts") if isinstance(payload, dict) else None
        match = next((a for a in accounts or [] if isinstance(a, dict) and a.get("label") == args.pi_label), None)
        if match is None or not isinstance(match.get("credential"), dict):
            raise SystemExit(f"no logged-in account labelled {args.pi_label!r} in {source}")
        credential = match["credential"]
        record = {
            "access_token": credential.get("access"),
            "refresh_token": credential.get("refresh"),
            # pi stores milliseconds since epoch.
            "expires_at": float(credential.get("expires") or 0) / 1000.0,
            "token_type": credential.get("tokenType") or "Bearer",
        }
    else:
        record = payload
    try:
        resolver.write(record)
    except (CredentialError, TypeError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 2
    print(json.dumps({"ok": True, "pool": pool.pool_id, "account": account.account_id, **resolver.describe()}, indent=2, sort_keys=True))
    return 0


def cmd_pool_check(args: argparse.Namespace) -> int:
    """Resolve every account credential once (refreshing OAuth tokens when
    expired) without contacting the model endpoint."""
    cfg = load_config(args.config)
    registry = _pool_registry(cfg)
    pool = registry.get(args.pool_id)
    if pool is None:
        raise SystemExit(f"unknown or disabled credential pool: {args.pool_id!r}")
    results = {}
    ok = True
    for account in pool.accounts:
        try:
            token = pool.credential(account)
            results[account.account_id] = {"ok": True, "token_length": len(token), **account.resolver.describe()}
        except Exception as exc:
            ok = False
            results[account.account_id] = {"ok": False, "error": f"{type(exc).__name__}: {exc}", **account.resolver.describe()}
    print(json.dumps({"ok": ok, "pool": pool.pool_id, "accounts": results}, indent=2, sort_keys=True))
    return 0 if ok else 2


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
    # The optional slot is populated by `_rewrite_model_onboard_argv` for
    # `model onboard <id>` and by the existing verb shape for
    # `model <id> {load,unload,warm,probe}`. Both grammars are accepted.
    m.add_argument("model_id", nargs="?", help="Required for load/unload/warm/probe; for `onboard` the id comes before this token.")
    msub = m.add_subparsers(dest="model_cmd", required=True)
    for name in ("load", "unload", "warm", "probe"):
        mm = msub.add_parser(name)
        mm.set_defaults(func=cmd_model)
    onboard = msub.add_parser(
        "onboard",
        help="Discover upstream capabilities and synthesise a config stub for <model_id>.",
        description=(
            "Run a structured, timeboxed probe against the live endpoint for "
            "<model_id> and print a proposed Citadel policy entry. With "
            "--apply --yes the stub is merged into the active config "
            "atomically; without those flags the live config is not touched."
        ),
    )
    # `onboard` does NOT take its own positional — it inherits `<model_id>`
    # from the parent `model` parser (so `model onboard <id> ...` and
    # `model <id> onboard ...` both work after _rewrite_model_onboard_argv).
    onboard.add_argument("--endpoint", help="Override the endpoint base URL (e.g. https://api.openai.com/v1).")
    onboard.add_argument("--provider", help="Pin the endpoint by config name (e.g. anthropic, google, azure-openai-responses).")
    onboard.add_argument("--apply", action="store_true", help="Persist the proposed stub (requires --yes).")
    onboard.add_argument("--yes", action="store_true", help="Skip the interactive confirm prompt when --apply is set.")
    onboard.add_argument("--probe-timeout", type=float, default=30.0, help="Per-probe HTTP timeout in seconds (default: 30).")
    onboard.set_defaults(func=cmd_model_onboard)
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
    pool = sub.add_parser("pool", help="Manage HTTP credential pools (multi-account rotation).")
    psub = pool.add_subparsers(dest="pool_cmd", required=True)
    pstatus = psub.add_parser("status", help="Show configured pools, accounts, and token-store health.")
    pstatus.add_argument("pool_id", nargs="?")
    pstatus.set_defaults(func=cmd_pool_status)
    plogin = psub.add_parser("login", help="Enrol an oauth2_refresh_token account via RFC 8628 device code.")
    plogin.add_argument("pool_id")
    plogin.add_argument("account_id")
    plogin.add_argument("--timeout", type=float, default=600.0, help="Seconds to wait for authorization (default: 600).")
    plogin.set_defaults(func=cmd_pool_login)
    pimport = psub.add_parser("import", help="Import tokens into an account store from a JSON file (or pi-grok-cli accounts.json with --pi-label).")
    pimport.add_argument("pool_id")
    pimport.add_argument("account_id")
    pimport.add_argument("--source", required=True, help="Path to the JSON file to import from.")
    pimport.add_argument("--pi-label", help="Account label inside a pi-grok-cli accounts.json.")
    pimport.set_defaults(func=cmd_pool_import)
    pcheck = psub.add_parser("check", help="Resolve every account credential once (refreshes expired OAuth tokens).")
    pcheck.add_argument("pool_id")
    pcheck.set_defaults(func=cmd_pool_check)
    return p


def _rewrite_model_onboard_argv(argv: list[str]) -> list[str]:
    """Reorder `model onboard <id> ...` into `model <id> onboard ...`.

    The argparse grammar uses ``model <model_id> {load,unload,warm,probe,onboard}``
    so the existing shape must stay intact (every ``model <id> load`` invocation
    still works). But the task grammar is ``model onboard <model_id>``, and
    ``argparse`` greedily takes the optional ``model_id`` slot first, leaving
    ``<id>`` to be rejected as an unknown subcommand. We rewrite the argv
    transparently here so both grammars work.

    The rewrite must handle ``--config /path/to/cfg model onboard <id>``
    (operator-level flag before the verb) as well as
    ``model onboard <id> --config /path`` (flag after the verb). In both
    cases we locate the ``model onboard`` pair and lift the next non-flag
    token out as ``model_id``.
    """
    if len(argv) < 3:
        return argv
    # Find the index of `model`.  Anything before it (typically just
    # `--config` / `--config <path>`) is left untouched.
    model_idx = None
    i = 0
    while i < len(argv):
        if argv[i] == "model":
            model_idx = i
            break
        if argv[i].startswith("--"):
            # Skip `--config <path>` and friends. Heuristic: a flag with a
            # leading-dash value gets paired with the next token; `--key=val`
            # is self-contained.
            if "=" not in argv[i] and i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                i += 2
                continue
        i += 1
    if model_idx is None:
        return argv
    if model_idx + 1 >= len(argv) or argv[model_idx + 1] != "onboard":
        return argv
    # Find the first non-flag token after `onboard` to lift as the model_id.
    tail = argv[model_idx + 2:]
    new_tail: list[str] = []
    model_id: str | None = None
    i = 0
    while i < len(tail):
        token = tail[i]
        if token.startswith("--"):
            new_tail.append(token)
            i += 1
            if i < len(tail) and not tail[i].startswith("--") and "=" not in token:
                new_tail.append(tail[i])
                i += 1
            continue
        if model_id is None:
            model_id = token
            i += 1
            continue
        new_tail.append(token)
        i += 1
    if model_id is None:
        return argv
    return [*argv[:model_idx], "model", model_id, "onboard", *new_tail] + list(argv[model_idx + 2 + len(tail):])  # noqa: E501


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    argv = _rewrite_model_onboard_argv(argv)
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
