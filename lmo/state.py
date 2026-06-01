from __future__ import annotations

from pathlib import Path
import json
import sqlite3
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
"""


class StateStore:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def record_event(self, kind: str, payload: dict[str, Any]) -> None:
        self.conn.execute(
            "insert into events (ts, kind, payload) values (?, ?, ?)",
            (time.time(), kind, json.dumps(payload, sort_keys=True)),
        )
        self.conn.commit()

    def save_receipt(self, kind: str, payload: dict[str, Any]) -> str:
        receipt_id = payload.get("receipt_id") or str(uuid.uuid4())
        payload = {**payload, "receipt_id": receipt_id}
        self.conn.execute(
            "insert or replace into receipts (receipt_id, ts, kind, payload) values (?, ?, ?, ?)",
            (receipt_id, time.time(), kind, json.dumps(payload, sort_keys=True)),
        )
        self.conn.commit()
        self.record_event("receipt_saved", {"kind": kind, "receipt_id": receipt_id})
        return receipt_id

    def save_catalog(self, records: list[ModelRecord]) -> None:
        with self.conn:
            for r in records:
                self.conn.execute(
                    """insert into model_snapshots (model_id, provider, endpoint, route_model, payload, checked_at)
                    values (?, ?, ?, ?, ?, ?)
                    on conflict(model_id) do update set provider=excluded.provider, endpoint=excluded.endpoint,
                    route_model=excluded.route_model, payload=excluded.payload, checked_at=excluded.checked_at""",
                    (r.id, r.provider, r.endpoint, r.route_model, json.dumps(r.to_dict(), sort_keys=True), r.checked_at),
                )
        self.record_event("catalog_saved", {"count": len(records)})

    def load_catalog(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("select payload from model_snapshots order by model_id").fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def update_model_payload(self, model_id: str, **fields: Any) -> dict[str, Any] | None:
        row = self.conn.execute("select payload from model_snapshots where model_id=?", (model_id,)).fetchone()
        if not row:
            return None
        payload = json.loads(row["payload"])
        payload.update(fields)
        payload["checked_at"] = time.time()
        self.conn.execute(
            "update model_snapshots set payload=?, checked_at=? where model_id=?",
            (json.dumps(payload, sort_keys=True), payload["checked_at"], model_id),
        )
        self.conn.commit()
        self.record_event("model_state_updated", {"model_id": model_id, "fields": sorted(fields)})
        return payload

    def active_lease(self, now: float | None = None) -> dict[str, Any] | None:
        now = now or time.time()
        row = self.conn.execute(
            "select * from benchmark_leases where released_at is null and expires_at > ? order by acquired_at asc limit 1",
            (now,),
        ).fetchone()
        return dict(row) if row else None

    def acquire_lease(self, holder: str, model_id: str | None = None, ttl_seconds: int = 3600) -> dict[str, Any]:
        now = time.time()
        existing = self.active_lease(now)
        if existing:
            return {"ok": False, "reason": "lease_active", "lease": existing}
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
        now = time.time()
        cur = self.conn.execute(
            "update benchmark_leases set released_at=? where lease_id=? and released_at is null",
            (now, lease_id),
        )
        self.conn.commit()
        ok = cur.rowcount == 1
        self.record_event("lease_released" if ok else "lease_release_miss", {"lease_id": lease_id})
        return {"ok": ok, "lease_id": lease_id}
