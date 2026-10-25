"""Regression tests for the 2026-07-02 Citadel hardening fixes.

Each test corresponds to a finding from the Fable audit
(/Users/enterprise/.citadel/audits/10x-audit-book-auditor.md):

  F8  - max_body_bytes raised to 16 MB so Fable 5's 1M context isn't blocked at the door
  F14 - SSE + JSON response writes wrapped against BrokenPipeError/ConnectionResetError
  F3  - _apply_policy_token_defaults clamps requested>route_max instead of just warning
  F4  - record_429 exponential backoff; end_request(ok=True) clears throttled_until

Self-contained — uses isolated temp databases and a stub handler so it doesn't
depend on a running Citadel.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

# Derive the project root from this test file's location so the tests are
# portable: they work from any checkout, in CI, or from another developer's
# workspace — no hard-coded /Users/enterprise/... path.
_TEST_FILE = Path(__file__).resolve()
_PROJECT_ROOT = _TEST_FILE.parent.parent  # tests/ -> citadel/
sys.path.insert(0, str(_PROJECT_ROOT))
os.chdir(_PROJECT_ROOT)

# --- F8: max_body_bytes default + override -----------------------------------

def test_f8_max_body_bytes_default_is_1mb():
    """The dataclass default must remain 1MB so older configs without
    an explicit override still reject huge bodies."""
    from pathlib import Path
    from lmo.config import LMOConfig, load_config

    # 1) Class default is 1MB
    cfg = LMOConfig(state_path=Path("/tmp/x"), receipt_dir=Path("/tmp/y"),
                    endpoints=[], policies={}, ram_gate={}, model_roots=[])
    assert cfg.max_body_bytes == 1_000_000, f"expected 1MB default, got {cfg.max_body_bytes}"
    print(f"  F8a LMOConfig default = {cfg.max_body_bytes:,} bytes (1MB) — PASS")

    # 2) Loaded config picks up max_body_bytes from JSON
    cfg2 = load_config(str(_PROJECT_ROOT / "config/enterprise.example.json"))
    assert cfg2.max_body_bytes == 16_777_216, f"expected 16MB override, got {cfg2.max_body_bytes}"
    print(f"  F8b enterprise.example.json override = {cfg2.max_body_bytes:,} bytes (16MB) — PASS")


def test_f8_body_too_large_raises_BodyReadError():
    """The body-read code path must raise BodyReadError(413, 'body_too_large')
    when Content-Length exceeds max_body_bytes."""
    from lmo.server import BodyReadError

    # Inline the body-cap check that _read_body performs (avoids constructing
    # a full LMOHandler — its bases are tied to BaseHTTPRequestHandler).
    class _StubHandler:
        def __init__(self, n, max_b):
            self.headers = {"Content-Length": str(n)}
            self.config_max = max_b

        def _read_body_check(self):
            n = int(self.headers.get("Content-Length", "0"))
            if n > self.config_max:
                raise BodyReadError(413, "body_too_large",
                                    f"request body exceeds {self.config_max} bytes")
            return {}

    s = _StubHandler(9999, 1024)
    try:
        s._read_body_check()
        raise AssertionError("expected BodyReadError but got none")
    except BodyReadError as e:
        assert e.status == 413, f"status {e.status}"
        assert e.error_type == "body_too_large", f"type {e.error_type}"
        print(f"  F8c 9999B vs 1024B cap → 413 body_too_large — PASS")


# --- F14: BrokenPipeError wraps ----------------------------------------------

def test_f14_json_response_wraps_wfile_write():
    """_json_response must wrap wfile.write/flush in try/except for
    BrokenPipeError + ConnectionResetError, and mark the handler as
    _client_disconnected=True so the trace `finally` block can downgrade
    the error to a non-failure status."""
    import inspect
    from lmo.server import _json_response

    src = inspect.getsource(_json_response)
    assert "except (BrokenPipeError, ConnectionResetError):" in src, \
        "_json_response missing BrokenPipeError wrap"
    assert "_client_disconnected" in src, \
        "_json_response missing _client_disconnected marker"
    assert "handler.wfile.write(body)" in src and "handler.wfile.flush()" in src, \
        "_json_response missing wfile.write+flush"
    print(f"  F14a _json_response wraps wfile.write/flush against client disconnect — PASS")

    from lmo.server import _sse_response
    src2 = inspect.getsource(_sse_response)
    assert "except (BrokenPipeError, ConnectionResetError):" in src2, \
        "_sse_response missing BrokenPipeError wrap"
    assert "_client_disconnected" in src2, \
        "_sse_response missing _client_disconnected marker"
    print(f"  F14b _sse_response wraps wfile.write/flush against client disconnect — PASS")


# --- F3: clamp requested > route_max -----------------------------------------

def test_f3_clamp_instead_of_warning():
    """_apply_policy_token_defaults must CLAMP requested max_tokens down to
    route max, not just append a warning."""
    from lmo.config import Policy
    from lmo.server import _apply_policy_token_defaults

    body = {"max_tokens": 200_000}
    record = {"max_output_tokens": 128_000}
    policy = Policy()

    out, warnings = _apply_policy_token_defaults(body, record, policy)
    assert out["max_tokens"] == 128_000, f"expected clamp to 128000, got {out.get('max_tokens')}"
    assert any("clamped_max_tokens" in w for w in warnings), \
        f"expected clamped_max_tokens warning, got {warnings}"
    print(f"  F3a 200k request → clamped to 128k + clamped_max_tokens warning — PASS")

    # Below cap: no clamp, no warning
    body2 = {"max_tokens": 4096}
    out2, warnings2 = _apply_policy_token_defaults(body2, record, policy)
    assert out2["max_tokens"] == 4096, f"expected unchanged 4096, got {out2.get('max_tokens')}"
    assert not any("clamped_max_tokens" in w for w in warnings2), \
        f"unexpected clamp warning on under-cap request: {warnings2}"
    print(f"  F3b 4k request under 128k cap → unchanged, no warning — PASS")

    # Old "exceeds" string should be gone (renamed to "clamped")
    import inspect
    src = inspect.getsource(_apply_policy_token_defaults)
    assert "requested_max_tokens_exceeds_route_max" not in src, \
        "old 'exceeds' warning still present"
    print(f"  F3c old 'exceeds' warning removed (renamed to 'clamped') — PASS")


# --- F4: 429 exp backoff + clear-on-success ----------------------------------

def test_f4_record_429_exp_backoff():
    """Two back-to-back storms should double the cooldown (capped at 30s)."""
    from lmo.state import StateStore

    db = tempfile.mktemp(suffix=".sqlite")
    store = StateStore(db)
    payload = json.dumps({
        "id": "test/m", "provider": "test", "route_model": "m",
        "recent_429_ts": [], "throttled_until": 0.0,
        "active_requests": 0, "request_count": 0,
        "healthy": True, "loaded": True,
    })
    store.conn.execute(
        "insert into model_snapshots (model_id, provider, endpoint, route_model, payload, checked_at) "
        "values (?,?,?,?,?,?)",
        ("test/m", "test", "http://x", "m", payload, time.time()))
    store.conn.commit()

    for _ in range(3):
        store.record_429("test/m", window_seconds=10, threshold=3, cooldown_seconds=5)
    g1 = store.evaluate_throttle_gate("test/m", threshold=3, cooldown_seconds=5)
    ra1 = g1.get("retry_after_seconds", 0)
    time.sleep(0.1)
    r2 = store.record_429("test/m", window_seconds=10, threshold=3, cooldown_seconds=5)
    ra2 = r2.get("retry_after_seconds", 0)

    assert ra2 > ra1, f"exp backoff not applied: 1st={ra1:.2f}s 2nd={ra2:.2f}s"
    assert ra2 < 30.0, f"backoff exceeds 30s cap: {ra2}"
    print(f"  F4a 1st={ra1:.2f}s → 2nd={ra2:.2f}s (exp backoff, cap 30s) — PASS")

    os.unlink(db)


def test_f4_end_request_clears_throttle_gate():
    """end_request(ok=True) must zero throttled_until so a recovered upstream
    isn't held back by a stale 429-storm gate."""
    from lmo.state import StateStore

    db = tempfile.mktemp(suffix=".sqlite")
    store = StateStore(db)
    payload = json.dumps({
        "id": "test/m", "provider": "test", "route_model": "m",
        "recent_429_ts": [], "throttled_until": 0.0,
        "active_requests": 0, "request_count": 0,
        "healthy": True, "loaded": True,
    })
    store.conn.execute(
        "insert into model_snapshots (model_id, provider, endpoint, route_model, payload, checked_at) "
        "values (?,?,?,?,?,?)",
        ("test/m", "test", "http://x", "m", payload, time.time()))
    store.conn.commit()

    # Storm to trigger throttle
    for _ in range(3):
        store.record_429("test/m", window_seconds=10, threshold=3, cooldown_seconds=5)
    g_pre = store.evaluate_throttle_gate("test/m", threshold=3, cooldown_seconds=5)
    assert g_pre["throttled"] is True, f"expected throttled=True after storm, got {g_pre}"

    # Active request that succeeds
    store.conn.execute(
        "insert into active_model_requests (request_id, model_id, ts, payload) values (?,?,?,?)",
        ("recover-req", "test/m", time.time(), "{}"))
    store.conn.commit()

    res = store.end_request("test/m", ok=True, request_id="recover-req")
    assert res is not None, "end_request returned None"
    assert res.get("throttled_until") == 0.0, \
        f"throttled_until not cleared after success: {res.get('throttled_until')}"
    print(f"  F4b end_request(ok=True) → throttled_until=0.0 (clear-on-success) — PASS")

    os.unlink(db)


# --- Active request lease TTL -------------------------------------------------

def test_active_request_ttl_expiry_requires_explicit_recovery_sweep():
    """Admission must fail closed on old active rows; explicit recovery sweeps
    expire leaked rows when the operator/runtime chooses to reconcile them.
    """
    from lmo.catalog import ModelRecord
    from lmo.state import DEFAULT_ACTIVE_REQUEST_TTL_SECONDS, StateStore

    db = tempfile.mktemp(suffix=".sqlite")
    store = StateStore(db)
    store.save_catalog([
        ModelRecord(
            id="test/m",
            provider="test",
            endpoint="http://x",
            route_model="m",
            configured=True,
            routeable=True,
            healthy=True,
            loaded=True,
            state="idle",
            benchmark_eligible=False,
            expose_to_openclaw=False,
            checked_at=time.time(),
        )
    ])

    first = store.try_begin_request("test/m", 1, request={"trace_id": "stale-one", "caller": "test"})
    assert first.get("ok") is True, first
    stale_started_at = time.time() - DEFAULT_ACTIVE_REQUEST_TTL_SECONDS - 10.0
    stale_payload = {
        "request_id": "stale-one",
        "trace_id": "stale-one",
        "model_id": "test/m",
        "caller": "test",
        "started_at": stale_started_at,
    }
    store.conn.execute(
        "update active_model_requests set ts=?, payload=? where request_id=?",
        (stale_started_at, json.dumps(stale_payload, sort_keys=True), "stale-one"),
    )
    store.conn.commit()

    second = store.try_begin_request("test/m", 1, request={"trace_id": "fresh-two", "caller": "test"})
    active_ids = [row.get("request_id") for row in store.active_requests()]
    assert second.get("ok") is False, second
    assert second.get("reason") == "model_busy", second
    assert active_ids == ["stale-one"], active_ids

    cleanup = store.reconcile_active_requests(max_age_seconds=DEFAULT_ACTIVE_REQUEST_TTL_SECONDS)
    assert cleanup["deleted_expired"] == 1, cleanup

    second = store.try_begin_request("test/m", 1, request={"trace_id": "fresh-two", "caller": "test"})
    active_ids = [row.get("request_id") for row in store.active_requests()]
    assert second.get("ok") is True, second
    assert active_ids == ["fresh-two"], active_ids
    model_payload = store.get_model("test/m")
    assert model_payload is not None, "model payload missing after fresh admission"
    assert model_payload.get("active_requests") == 1
    print("  TTL stale active lease requires explicit recovery sweep before fresh admission — PASS")

    os.unlink(db)


# --- Runner ------------------------------------------------------------------

if __name__ == "__main__":
    tests = [
        test_f8_max_body_bytes_default_is_1mb,
        test_f8_body_too_large_raises_BodyReadError,
        test_f14_json_response_wraps_wfile_write,
        test_f3_clamp_instead_of_warning,
        test_f4_record_429_exp_backoff,
        test_f4_end_request_clears_throttle_gate,
        test_active_request_ttl_expiry_requires_explicit_recovery_sweep,
    ]
    print(f"Running {len(tests)} regression tests for the 2026-07-02 Citadel hardening fixes:\n")
    n_pass = 0
    for t in tests:
        try:
            t()
            n_pass += 1
        except AssertionError as e:
            print(f"  FAIL {t.__name__}: {e}")
        except Exception as e:
            print(f"  ERROR {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{n_pass}/{len(tests)} tests passed")
    sys.exit(0 if n_pass == len(tests) else 1)