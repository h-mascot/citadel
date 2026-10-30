#!/usr/bin/env python3
"""Run the isolated V08 migration/rollback compatibility receipt.

The current application has an additive schema bootstrap rather than a
separate migration command.  This receipt therefore seeds a database with
the schema created by the exact pre-wave1 executable, opens it with the
current ``StateStore`` twice, and then exercises both old and current CLI
status/read paths against the resulting database.
"""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterable


ROOT = Path(__file__).resolve().parents[1]
OLD_SHA = "17a614dcf72d615e62f66676484aea0821e11d67"
LOG_PATH = ROOT / ".lane" / "v08-migration.log"
NEW_TABLES = {"attempt_usage_ledger", "request_stream_outcomes"}


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _command_text(argv: Iterable[str]) -> str:
    return " ".join(shlex.quote(str(item)) for item in argv)


class ReceiptLog:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._file = path.open("w", encoding="utf-8")

    def write(self, text: str = "") -> None:
        self._file.write(text.rstrip("\n") + "\n")
        self._file.flush()

    def close(self) -> None:
        self._file.close()


def _env(pythonpath: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(pythonpath)
    env["PYTHONNOUSERSITE"] = "1"
    return env


def run_command(
    log: ReceiptLog,
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    log.write(f"$ {_command_text(argv)}")
    completed = subprocess.run(
        argv,
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    log.write(f"[exit {completed.returncode}]")
    log.write("stdout:")
    log.write(completed.stdout.rstrip("\n"))
    log.write("stderr:")
    log.write(completed.stderr.rstrip("\n"))
    if check and completed.returncode:
        raise RuntimeError(f"command failed with exit {completed.returncode}: {_command_text(argv)}")
    return completed


def _json_value(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"__blob_hex__": value.hex()}
    if isinstance(value, (str, int, float, type(None))):
        return value
    return repr(value)


def _quoted_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def database_snapshot(path: Path) -> dict[str, Any]:
    """Capture logical schema and rows, excluding SQLite's internal tables."""

    with sqlite3.connect(path) as conn:
        schema_rows = conn.execute(
            """
            SELECT type, name, tbl_name, sql
              FROM sqlite_master
             WHERE type IN ('table', 'index')
               AND name NOT LIKE 'sqlite_%'
             ORDER BY type, name
            """
        ).fetchall()
        tables = [row[1] for row in schema_rows if row[0] == "table"]
        table_data: dict[str, Any] = {}
        for table in tables:
            columns = [
                row[1]
                for row in conn.execute(f"PRAGMA table_info({_quoted_identifier(table)})")
            ]
            rows = conn.execute(
                f"SELECT * FROM {_quoted_identifier(table)} ORDER BY rowid"
            ).fetchall()
            table_data[table] = {
                "columns": columns,
                "rows": [[_json_value(value) for value in row] for row in rows],
            }
    return {
        "schema": [[_json_value(value) for value in row] for row in schema_rows],
        "tables": table_data,
    }


def project_snapshot(snapshot: dict[str, Any], tables: set[str]) -> dict[str, Any]:
    table_rows = [
        row
        for row in snapshot["schema"]
        if row[1] in tables or (row[0] == "index" and row[2] in tables)
    ]
    return {
        "schema": table_rows,
        "tables": {name: snapshot["tables"][name] for name in sorted(tables)},
    }


def table_names(snapshot: dict[str, Any]) -> set[str]:
    return set(snapshot["tables"])


def table_rows(path: Path, table: str) -> list[list[Any]]:
    with sqlite3.connect(path) as conn:
        rows = conn.execute(f"SELECT * FROM {_quoted_identifier(table)} ORDER BY rowid").fetchall()
    return [[_json_value(value) for value in row] for row in rows]


def count_rows(path: Path, table: str) -> int:
    with sqlite3.connect(path) as conn:
        return int(conn.execute(f"SELECT count(*) FROM {_quoted_identifier(table)}").fetchone()[0])


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def parse_json_stdout(completed: subprocess.CompletedProcess[str], label: str) -> dict[str, Any]:
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"{label} did not emit JSON: {exc}") from exc
    require(isinstance(payload, dict), f"{label} JSON payload is not an object")
    return payload


def main() -> int:
    log = ReceiptLog(LOG_PATH)
    old_tmp: Path | None = None
    try:
        log.write("V08 migration and rollback compatibility receipt")
        log.write(f"timestamp_utc={_utc_now()}")
        log.write(f"worktree={ROOT}")

        current_sha_result = run_command(
            log,
            ["git", "rev-parse", "HEAD"],
            cwd=ROOT,
            env=_env(ROOT),
        )
        current_sha = current_sha_result.stdout.strip()
        old_sha_result = run_command(
            log,
            ["git", "rev-parse", OLD_SHA],
            cwd=ROOT,
            env=_env(ROOT),
        )
        resolved_old_sha = old_sha_result.stdout.strip()
        require(resolved_old_sha == OLD_SHA, f"old SHA resolved unexpectedly: {resolved_old_sha}")
        log.write(f"current_sha={current_sha}")
        log.write(f"old_sha={resolved_old_sha}")

        evidence_dir = Path(tempfile.mkdtemp(prefix="v08-migration-", dir=ROOT / ".lane"))
        db_path = evidence_dir / "state.sqlite"
        config_path = evidence_dir / "disabled-config.json"
        log.write(f"evidence_dir={evidence_dir}")
        log.write(f"database={db_path}")

        old_tmp = Path(tempfile.mkdtemp(prefix="citadel-v08-old-", dir="/tmp"))
        old_checkout = old_tmp / "checkout"
        old_checkout.mkdir()
        old_archive = evidence_dir / "origin-main-17a614d.tar"
        log.write(f"old_checkout={old_checkout}")
        run_command(
            log,
            ["git", "archive", "--format=tar", "--output", str(old_archive), resolved_old_sha],
            cwd=ROOT,
            env=_env(ROOT),
        )
        run_command(
            log,
            ["tar", "-xf", str(old_archive), "-C", str(old_checkout)],
            cwd=ROOT,
            env=_env(ROOT),
        )

        seed_code = """
import sys
import time
from lmo.state import StateStore

path = sys.argv[1]
now = time.time()
store = StateStore(path)
store.save_trace({
    'trace_id': 'legacy-trace-001',
    'ts': now,
    'caller': 'v08-seed',
    'path': '/v1/chat/completions',
    'model_requested': 'legacy/model',
    'model_resolved': 'legacy/model',
    'upstream_model': 'legacy-upstream',
    'status': 200,
    'latency_ms': 7,
    'ok': True,
    'usage': {'input_tokens': 4, 'output_tokens': 2},
})
store.record_event('v08_legacy_seed', {'marker': 'legacy-event-001'})
store.save_route_health('legacy-route', {
    'ts': now,
    'ok': True,
    'latency_ms': 7,
    'marker': 'legacy-route-001',
})
store.close()
print('seeded legacy StateStore rows: traces=1 events=1 route_health=1')
"""
        run_command(
            log,
            [sys.executable, "-c", seed_code, str(db_path)],
            cwd=old_checkout,
            env=_env(old_checkout),
        )
        legacy_before = database_snapshot(db_path)
        legacy_tables = table_names(legacy_before)
        log.write(f"legacy_tables_before={sorted(legacy_tables)}")
        require("traces" in legacy_tables, "old schema did not create traces")
        require("events" in legacy_tables, "old schema did not create events")
        require("route_health" in legacy_tables, "old schema did not create route_health")
        require(not legacy_tables & NEW_TABLES, "old schema unexpectedly contains Wave 1 tables")
        require(count_rows(db_path, "traces") == 1, "legacy trace seed missing")

        current_env = _env(ROOT)
        migration_code = """
import sys
from lmo.state import StateStore

store = StateStore(sys.argv[1])
store.close()
print('current StateStore additive schema bootstrap complete')
"""
        run_command(
            log,
            [sys.executable, "-c", migration_code, str(db_path)],
            cwd=ROOT,
            env=current_env,
        )
        after_first = database_snapshot(db_path)
        require(NEW_TABLES <= table_names(after_first), "additive tables missing after first migration")
        require(
            project_snapshot(after_first, legacy_tables)
            == project_snapshot(legacy_before, legacy_tables),
            "legacy schema or rows changed during first migration",
        )
        require(
            table_names(after_first) - legacy_tables == NEW_TABLES,
            f"unexpected non-additive tables: {sorted(table_names(after_first) - legacy_tables)}",
        )
        log.write("migration_first=PASS additive tables created; legacy schema and rows identical")

        run_command(
            log,
            [sys.executable, "-c", migration_code, str(db_path)],
            cwd=ROOT,
            env=current_env,
        )
        after_second = database_snapshot(db_path)
        require(after_second == after_first, "second migration changed schema or data")
        log.write("migration_second=PASS exact logical database snapshot unchanged")

        marker_sql = (
            "INSERT INTO request_stream_outcomes ("
            "request_instance_id, correlation_id, trace_id, attempt_ordinal, "
            "upstream_stream_outcome, upstream_termination_reason, "
            "downstream_stream_outcome, downstream_termination_reason, "
            "provider_terminal_kind, observation_status, observation_reason, "
            "finalized_at_utc, record_schema_version"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        rollback_marker = (
            "v08-rollback-marker",
            "legacy-public",
            "legacy-trace-001",
            1,
            "completed",
            None,
            "completed",
            None,
            "completed",
            "complete",
            None,
            "2026-10-29T00:00:00Z",
            1,
        )
        with sqlite3.connect(db_path) as conn:
            conn.execute(marker_sql, rollback_marker)
            conn.commit()
        new_tables_before_compat = {
            name: table_rows(db_path, name) for name in sorted(NEW_TABLES)
        }
        log.write("rollback_marker=inserted into request_stream_outcomes for retention proof")

        config_path.write_text(
            json.dumps(
                {
                    "state_path": str(db_path),
                    "endpoints": [],
                    "model_roots": [],
                    "observability_wave1_enabled": False,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        current_status = run_command(
            log,
            [sys.executable, "-m", "lmo", "--config", str(config_path), "status"],
            cwd=ROOT,
            env=current_env,
        )
        current_payload = parse_json_stdout(current_status, "current disabled status")
        require(current_payload.get("ok") is True, "current disabled status did not report ok=true")
        require(
            json.loads(config_path.read_text(encoding="utf-8"))["observability_wave1_enabled"] is False,
            "disabled-mode config was not false",
        )
        require(
            {name: table_rows(db_path, name) for name in sorted(NEW_TABLES)}
            == new_tables_before_compat,
            "disabled current status rewrote additive rows",
        )
        log.write("disabled_current_mode=PASS current CLI status returned ok=true with flag false")

        old_status = run_command(
            log,
            [sys.executable, "-m", "lmo", "--config", str(config_path), "status"],
            cwd=old_checkout,
            env=_env(old_checkout),
        )
        old_status_payload = parse_json_stdout(old_status, "previous executable status")
        require(old_status_payload.get("ok") is True, "previous executable status did not report ok=true")
        old_who = run_command(
            log,
            [
                sys.executable,
                "-m",
                "lmo",
                "--config",
                str(config_path),
                "who",
                "--recent-seconds",
                "3600",
                "--limit",
                "20",
            ],
            cwd=old_checkout,
            env=_env(old_checkout),
        )
        old_who_payload = parse_json_stdout(old_who, "previous executable who")
        require(old_who_payload.get("ok") is True, "previous executable who did not report ok=true")
        require(old_who_payload.get("recent_count", 0) >= 1, "previous executable did not read seeded trace")
        log.write("previous_executable=PASS old CLI status and who operated on additive schema")

        legacy_after_rollback = database_snapshot(db_path)
        require(
            project_snapshot(legacy_after_rollback, legacy_tables)
            == project_snapshot(legacy_before, legacy_tables),
            "rollback compatibility changed legacy schema or rows",
        )
        new_tables_after_rollback = {
            name: table_rows(db_path, name) for name in sorted(NEW_TABLES)
        }
        require(new_tables_after_rollback == new_tables_before_compat, "rollback deleted or rewrote additive rows")
        require(NEW_TABLES <= table_names(legacy_after_rollback), "rollback removed additive tables")
        log.write("rollback=PASS old executable remained operational; no table deletion or data rewriting")

        log.write("VERDICT=PASS")
        log.write("V08 acceptance: migration, idempotence, preservation, previous executable, disabled mode, rollback")
        return 0
    except Exception as exc:  # noqa: BLE001 - receipt must preserve failure evidence
        log.write(f"VERDICT=FAIL {type(exc).__name__}: {exc}")
        return 1
    finally:
        if old_tmp is not None:
            log.write(f"old_checkout_retained={old_tmp}")
        log.close()


if __name__ == "__main__":
    raise SystemExit(main())
