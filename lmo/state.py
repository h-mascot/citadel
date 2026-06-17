from __future__ import annotations

from pathlib import Path
import json
import sqlite3
import threading
import time
import uuid
from typing import Any

from .catalog import ModelRecord

SCHEMA = """
create table if not exists model_snapshots (
  model_id text primary key,
  provider text not null,
  endpoint text not null,
  route_model text not null,
  payload text not null,
  checked_at real not null
);
create table if not exists events (
  id integer primary key autoincrement,
  ts real not null,
  kind text not null,
  payload text not null
);
create table if not exists benchmark_leases (
  lease_id text primary key,
  holder text not null,
  model_id text,
  acquired_at real not null,
  expires_at real not null,
  released_at real
);
create table if not exists receipts (
  receipt_id text primary key,
  ts real not null,
  kind text not null,
  payload text not null
);
create table if not exists traces (
  trace_id text primary key,
  ts real not null,
  caller text,
  path text not null,
  model_requested text,
  model_resolved text,
  upstream_model text,
  status integer,
  latency_ms integer,
  ok integer not null,
  error_type text,
  prompt_hash text,
  response_hash text,
  input_tokens integer,
  output_tokens integer,
  payload text not null
);
create index if not exists idx_traces_ts on traces(ts desc);
create index if not exists idx_traces_model_requested on traces(model_requested);
create table if not exists route_health (
  route_id text primary key,
  ts real not null,
  ok integer not null,
  latency_ms integer,
  payload text not null
);
"""

RUNTIME_FIELDS = {
    "active_requests",
    "request_count",
    "last_used_at",
    "last_request_started_at",
    "last_unload_reason",
    "last_load_result",
    "last_unload_result",
    "last_probe",
    "last_error_at",
    "recent_429_ts",
    "throttled_until",
}


class StateStore:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def record_event(self, kind: str, payload: dict[str, Any]) -> None:
        with self._lock:
            self.conn.execute(
                "insert into events (ts, kind, payload) values (?, ?, ?)",
                (time.time(), kind, json.dumps(payload, sort_keys=True)),
            )
            self.conn.commit()

    def recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("select id, ts, kind, payload from events order by id desc limit ?", (limit,)).fetchall()
            return [{"id": r["id"], "ts": r["ts"], "kind": r["kind"], "payload": json.loads(r["payload"])} for r in rows]

    def save_receipt(self, kind: str, payload: dict[str, Any]) -> str:
        with self._lock:
            receipt_id = payload.get("receipt_id") or str(uuid.uuid4())
            payload = {**payload, "receipt_id": receipt_id}
            self.conn.execute(
                "insert or replace into receipts (receipt_id, ts, kind, payload) values (?, ?, ?, ?)",
                (receipt_id, time.time(), kind, json.dumps(payload, sort_keys=True)),
            )
            self.conn.commit()
            self.record_event("receipt_saved", {"kind": kind, "receipt_id": receipt_id})
            return receipt_id

    def save_trace(self, trace: dict[str, Any], retention_limit: int = 10_000) -> str:
        with self._lock:
            trace_id = str(trace["trace_id"])
            payload = dict(trace)
            ts = float(payload.get("ts") or time.time())
            usage_obj = payload.get("usage")
            usage = usage_obj if isinstance(usage_obj, dict) else {}
            self.conn.execute(
                """insert or replace into traces
                (trace_id, ts, caller, path, model_requested, model_resolved, upstream_model, status, latency_ms, ok, error_type, prompt_hash, response_hash, input_tokens, output_tokens, payload)
                values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    trace_id,
                    ts,
                    payload.get("caller"),
                    payload.get("path") or "",
                    payload.get("model_requested"),
                    payload.get("model_resolved"),
                    payload.get("upstream_model"),
                    payload.get("status"),
                    payload.get("latency_ms"),
                    1 if payload.get("ok") else 0,
                    payload.get("error_type"),
                    payload.get("prompt_hash"),
                    payload.get("response_hash"),
                    usage.get("input_tokens") or usage.get("prompt_tokens"),
                    usage.get("output_tokens") or usage.get("completion_tokens"),
                    json.dumps(payload, sort_keys=True),
                ),
            )
            # Fable 5 L2 (2026-06-12): retention prune moved out of the
            # request hot path into a background thread (see
            # `LMOHTTPServer._retention_loop`). The hot path now only
            # inserts; the prune runs every 60s.
            self.conn.commit()
            return trace_id

    def prune_traces(self, retention_limit: int = 10_000) -> int:
        """Delete traces beyond the retention limit. Returns rowcount.

        Called from a background thread. Cheap: uses
        `ts < (SELECT ts FROM traces ORDER BY ts DESC LIMIT 1 OFFSET ?)`
        so the subquery materializes only the boundary row.
        """
        if retention_limit <= 0:
            return 0
        with self._lock:
            # Keep the N newest; delete everything older than the
            # Nth-newest. With N=10 and 15 traces, OFFSET 9 LIMIT 1
            # returns the 10th-newest row, and `ts <` keeps it and
            # the 9 newer, deleting the 5 older.
            cursor = self.conn.execute(
                "delete from traces where ts < ("
                "  select ts from traces order by ts desc limit 1 offset ?"
                ")",
                (retention_limit - 1,),
            )
            self.conn.commit()
            return cursor.rowcount

    def recent_traces(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("select payload from traces order by ts desc limit ?", (limit,)).fetchall()
            return [json.loads(row["payload"]) for row in rows]

    def get_trace(self, trace_id: str) -> dict[str, Any] | None:
        """Fetch a single trace by id. Returns None if not found.

        Fable 5 O1 (2026-06-12): operators previously had to grep the
        SQLite file when they had a `X-Citadel-Trace-Id` from a failed
        client request.
        """
        with self._lock:
            row = self.conn.execute(
                "select payload from traces where trace_id = ? order by ts desc limit 1",
                (trace_id,),
            ).fetchone()
            return json.loads(row["payload"]) if row else None

    def related_traces(
        self,
        model_requested: str,
        *,
        around_ts: float,
        window_seconds: float = 60.0,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """Traces for the same model within ±window_seconds of `around_ts`.

        Used by the `/admin/traces/<id>` endpoint to surface context:
        "this trace failed; here are the previous N attempts for the
        same model around the same time".
        """
        with self._lock:
            lo = around_ts - window_seconds
            hi = around_ts + window_seconds
            rows = self.conn.execute(
                "select payload from traces "
                "where json_extract(payload, '$.model_requested') = ? "
                "and ts between ? and ? "
                "order by ts desc limit ?",
                (model_requested, lo, hi, limit + 1),
            ).fetchall()
            return [json.loads(row["payload"]) for row in rows]

    def save_route_health(self, route_id: str, payload: dict[str, Any]) -> None:
        with self._lock:
            data = {**payload, "route_id": route_id}
            self.conn.execute(
                "insert or replace into route_health (route_id, ts, ok, latency_ms, payload) values (?, ?, ?, ?, ?)",
                (route_id, float(data.get("ts") or time.time()), 1 if data.get("ok") else 0, data.get("latency_ms"), json.dumps(data, sort_keys=True)),
            )
            self.conn.commit()

    def route_health(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("select payload from route_health order by ts desc").fetchall()
            return [json.loads(row["payload"]) for row in rows]

    def _existing_payload(self, model_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("select payload from model_snapshots where model_id=?", (model_id,)).fetchone()
        return json.loads(row["payload"]) if row else None

    def save_catalog(self, records: list[ModelRecord]) -> None:
        now = time.time()
        model_ids = {r.id for r in records}
        with self._lock, self.conn:
            if model_ids:
                placeholders = ",".join("?" for _ in model_ids)
                self.conn.execute(f"delete from model_snapshots where model_id not in ({placeholders})", tuple(model_ids))
            else:
                self.conn.execute("delete from model_snapshots")
            for r in records:
                payload = r.to_dict()
                existing = self._existing_payload(r.id)
                if existing:
                    for key in RUNTIME_FIELDS:
                        if key in existing and key not in payload:
                            payload[key] = existing[key]
                    payload["active_requests"] = int(existing.get("active_requests", 0) or 0)
                    payload["request_count"] = int(existing.get("request_count", 0) or 0)
                    payload["last_used_at"] = existing.get("last_used_at") or (now if payload.get("loaded") else None)
                else:
                    payload["active_requests"] = 0
                    payload["request_count"] = 0
                    payload["last_used_at"] = now if payload.get("loaded") else None
                self.conn.execute(
                    """insert into model_snapshots (model_id, provider, endpoint, route_model, payload, checked_at)
                    values (?, ?, ?, ?, ?, ?)
                    on conflict(model_id) do update set provider=excluded.provider, endpoint=excluded.endpoint,
                    route_model=excluded.route_model, payload=excluded.payload, checked_at=excluded.checked_at""",
                    (r.id, r.provider, r.endpoint, r.route_model, json.dumps(payload, sort_keys=True), r.checked_at),
                )
        self.record_event("catalog_saved", {"count": len(records)})

    def load_catalog(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("select payload from model_snapshots order by model_id").fetchall()
            return [json.loads(row["payload"]) for row in rows]

    def get_model(self, model_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._existing_payload(model_id)

    def update_model_payload(self, model_id: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock:
            payload = self._existing_payload(model_id)
            if not payload:
                return None
            payload.update(fields)
            payload["checked_at"] = time.time()
            self.conn.execute(
                "update model_snapshots set payload=?, checked_at=? where model_id=?",
                (json.dumps(payload, sort_keys=True), payload["checked_at"], model_id),
            )
            self.conn.commit()
            self.record_event("model_state_updated", {"model_id": model_id, "fields": sorted(fields)})
            return payload

    def try_begin_request(self, model_id: str, max_concurrent_requests: int) -> dict[str, Any]:
        with self._lock:
            payload = self._existing_payload(model_id)
            if not payload:
                return {"ok": False, "reason": "model_not_found"}
            active_before = int(payload.get("active_requests", 0) or 0)
            if active_before >= max_concurrent_requests:
                return {"ok": False, "reason": "model_busy", "active_requests": active_before, "max_concurrent_requests": max_concurrent_requests, "payload": payload}
            now = time.time()
            active = active_before + 1
            count = int(payload.get("request_count", 0) or 0) + 1
            payload.update({"active_requests": active, "request_count": count, "last_request_started_at": now, "state": "busy"})
            self.conn.execute("update model_snapshots set payload=?, checked_at=? where model_id=?", (json.dumps(payload, sort_keys=True), now, model_id))
            self.conn.commit()
            self.record_event("request_started", {"model_id": model_id, "active_requests": active})
            return {"ok": True, "payload": payload}

    def record_429(
        self,
        model_id: str,
        *,
        window_seconds: float = 5.0,
        threshold: int = 3,
        cooldown_seconds: float = 5.0,
    ) -> dict[str, Any]:
        """Append a 429 timestamp to the model's sliding-window ring.

        Returns the updated record plus a `recent_429_count` field. The
        proxy checks this on every request; once the count crosses the
        configured threshold, the next request gets a synthesised
        `model_throttled` 503 with `Retry-After: storm_cooldown_seconds`
        so the upstream gets a chance to drain.

        Fable 5 hardening (2026-06-17).
        """
        with self._lock:
            payload = self._existing_payload(model_id)
            if not payload:
                return {}
            now = time.time()
            cutoff = now - float(window_seconds)
            ring = [float(x) for x in (payload.get("recent_429_ts") or []) if float(x) >= cutoff]
            ring.append(now)
            payload["recent_429_ts"] = ring[-32:]  # cap ring at 32
            gate_until = float(payload.get("throttled_until", 0) or 0)
            if len(ring) >= max(1, int(threshold)):
                gate_until = max(gate_until, now + float(cooldown_seconds))
            payload["throttled_until"] = gate_until if gate_until > now else 0.0
            self.conn.execute("update model_snapshots set payload=?, checked_at=? where model_id=?", (json.dumps(payload, sort_keys=True), now, model_id))
            self.conn.commit()
            payload["recent_429_count"] = len(ring)
            payload["retry_after_seconds"] = max(0.0, float(payload.get("throttled_until", 0) or 0) - now)
            return payload

    def evaluate_throttle_gate(
        self,
        model_id: str,
        threshold: int,
        cooldown_seconds: float,
        *,
        window_seconds: float = 5.0,
    ) -> dict[str, Any]:
        """Check whether the model is currently in throttle-gate mode.

        Returns a dict with `throttled` (bool), `retry_after_seconds`
        (float, only set if throttled), and `recent_429_count` (int).
        Fable 5 hardening (2026-06-17).
        """
        with self._lock:
            payload = self._existing_payload(model_id)
            if not payload:
                return {"throttled": False, "recent_429_count": 0}
            now = time.time()
            ring = [float(x) for x in (payload.get("recent_429_ts") or [])]
            cutoff = now - float(window_seconds)
            recent = [t for t in ring if t >= cutoff]
            gate_until = float(payload.get("throttled_until", 0) or 0)
            if len(recent) >= max(1, int(threshold)):
                gate_until = max(gate_until, now + float(cooldown_seconds))
            throttled = gate_until > now
            payload["recent_429_ts"] = recent[-32:]
            payload["throttled_until"] = gate_until if throttled else 0.0
            self.conn.execute("update model_snapshots set payload=?, checked_at=? where model_id=?", (json.dumps(payload, sort_keys=True), now, model_id))
            self.conn.commit()
            return {
                "throttled": bool(throttled),
                "retry_after_seconds": max(0.0, gate_until - now) if throttled else 0.0,
                "recent_429_count": len(recent),
            }

    def begin_request(self, model_id: str) -> dict[str, Any] | None:
        result = self.try_begin_request(model_id, 10**9)
        return result.get("payload") if result.get("ok") else None

    def end_request(self, model_id: str, *, ok: bool, error: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            payload = self._existing_payload(model_id)
            if not payload:
                return None
            now = time.time()
            active = max(0, int(payload.get("active_requests", 0) or 0) - 1)
            fields: dict[str, Any] = {"active_requests": active, "last_used_at": now}
            if ok:
                fields.update({"state": "idle" if active == 0 else "busy", "healthy": True, "loaded": True, "error": None})
            else:
                # A transient upstream failure should not leave the model stuck in
                # `busy`; otherwise the next request tries to cold-load even for
                # always-on cloud/static endpoints and fails with a misleading
                # local_model_unavailable/no_load_command_configured error.
                fields.update({"state": "idle" if active == 0 else "busy", "last_error_at": now, "error": error})
            payload.update(fields)
            self.conn.execute("update model_snapshots set payload=?, checked_at=? where model_id=?", (json.dumps(payload, sort_keys=True), now, model_id))
            self.conn.commit()
            self.record_event("request_finished", {"model_id": model_id, "active_requests": active, "ok": ok, "error": error})
            return payload

    def idle_unload_candidates(self, policies: dict[str, Any], now: float | None = None) -> list[tuple[dict[str, Any], Any, float]]:
        now = now or time.time()
        candidates: list[tuple[dict[str, Any], Any, float]] = []
        for record in self.load_catalog():
            policy = policies.get(record.get("id")) or policies.get(record.get("provider")) or policies.get("default")
            if not policy or getattr(policy, "keep_resident", False):
                continue
            if not record.get("loaded") or record.get("active_requests", 0):
                continue
            if record.get("provider") != "ollama" and not getattr(policy, "unload_command", []):
                continue
            ttl = int(getattr(policy, "idle_ttl_seconds", 0) or 0)
            if ttl < 0:
                continue
            last_used = record.get("last_used_at") or record.get("checked_at")
            if last_used is None:
                continue
            idle_for = now - float(last_used)
            if idle_for >= ttl:
                candidates.append((record, policy, idle_for))
        return candidates

    def active_lease(self, now: float | None = None) -> dict[str, Any] | None:
        with self._lock:
            now = now or time.time()
            row = self.conn.execute(
                "select * from benchmark_leases where released_at is null and expires_at > ? order by acquired_at asc limit 1",
                (now,),
            ).fetchone()
            return dict(row) if row else None

    def acquire_lease(self, holder: str, model_id: str | None = None, ttl_seconds: int = 3600) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            row = self.conn.execute(
                "select * from benchmark_leases where released_at is null and expires_at > ? order by acquired_at asc limit 1",
                (now,),
            ).fetchone()
            if row:
                return {"ok": False, "reason": "lease_active", "lease": dict(row)}
            lease = {
                "lease_id": str(uuid.uuid4()),
                "holder": holder,
                "model_id": model_id,
                "acquired_at": now,
                "expires_at": now + ttl_seconds,
                "released_at": None,
            }
            self.conn.execute(
                "insert into benchmark_leases (lease_id, holder, model_id, acquired_at, expires_at, released_at) values (?, ?, ?, ?, ?, ?)",
                (lease["lease_id"], holder, model_id, lease["acquired_at"], lease["expires_at"], None),
            )
            self.conn.commit()
            self.record_event("lease_acquired", lease)
            return {"ok": True, "lease": lease}

    def release_lease(self, lease_id: str) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            cur = self.conn.execute(
                "update benchmark_leases set released_at=? where lease_id=? and released_at is null",
                (now, lease_id),
            )
            self.conn.commit()
            ok = cur.rowcount == 1
            self.record_event("lease_released" if ok else "lease_release_miss", {"lease_id": lease_id})
            return {"ok": ok, "lease_id": lease_id}
