# Citadel test suite

Citadel is a runtime-agnostic local model control plane used by multiple
AI harnesses — Hermes, OpenClaw, Codex, Claude Code, Factory Droid, and
any future harness built on top of them. The test suite is structured
so a single run produces identical results regardless of which harness
invokes it.

## TL;DR

```bash
# Default — runs on every harness. Runtime-only tests are skipped.
python3 -m pytest tests/ -q

# Hermes-explicit — opt in to Hermes-only integration tests too.
CITADEL_TEST_REQUIRED_RUNTIME=hermes python3 -m pytest tests/ -q

# Negative control — run under a different harness name; Hermes-only
# tests are still cleanly skipped, no errors, exit 0.
CITADEL_TEST_REQUIRED_RUNTIME=openclaw python3 -m pytest tests/ -q
```

## Layout

| Path | What lives here | When it runs |
|------|-----------------|--------------|
| `tests/test_*.py` | Runtime-agnostic tests of Citadel's product surface | **Always** — under any harness |
| `tests/hermes_only/test_*.py` | Integration tests that need Hermes runtime context | Only when `CITADEL_TEST_REQUIRED_RUNTIME=hermes` |
| `tests/conftest.py` | Skip-by-default hooks + per-test tmp workspace | (config only) |
| `../pytest.ini` | Marker registration + `--strict-markers` | (config only) |

If a test currently imports `hermes_agent`, calls a `hermes` CLI binary,
reads `~/.hermes/...`, or otherwise needs a live Hermes runtime, it
belongs in `tests/hermes_only/` and must carry
`@pytest.mark.hermes_only` (plus the module-level `pytestmark` line).

## Per-runtime instructions

The list below is exhaustive for runtimes explicitly recognized by
`tests/conftest.py` — adding a new runtime requires extending the
`RUNTIMES` tuple plus a matching `pytest.ini` marker.

### Hermes

Standard invoker. Runs all tests by default.

```bash
CITADEL_TEST_REQUIRED_RUNTIME=hermes python3 -m pytest tests/ -q
```

If unset (the default), `hermes_only` tests are skipped.

### OpenClaw / Codex / Claude Code / Factory Droid

Same payload as Hermes; the env-var name is the only thing that
changes. Any value other than the matching runtime cleanly skips the
runtime-specific tests:

```bash
CITADEL_TEST_REQUIRED_RUNTIME=openclaw   python3 -m pytest tests/ -q
CITADEL_TEST_REQUIRED_RUNTIME=codex     python3 -m pytest tests/ -q
CITADEL_TEST_REQUIRED_RUNTIME=claude_code python3 -m pytest tests/ -q
CITADEL_TEST_REQUIRED_RUNTIME=factory   python3 -m pytest tests/ -q
```

Under these invocations, hermes_only tests are skipped (not failed).
This is the design intent — the suite reports "X skipped" so each
harness's CI sees green.

### Unrecognized / unset

When `CITADEL_TEST_REQUIRED_RUNTIME` is empty or not in the recognized
list, every `<runtime>_only` test is skipped. That's the safe default.

## Writing a Hermes-only test

```python
# tests/hermes_only/test_my_thing.py
"""Hermes integration smoke test — skipped unless Hermes runtime is live."""

import pytest

pytestmark = pytest.mark.hermes_only


def test_my_thing():
    import shutil
    if shutil.which("hermes") is None:
        pytest.skip("hermes CLI not on PATH")

    # ...real test...
```

The `pytestmark` line is required — it tags every test in the file at
collection time. Without it, a single unguarded `import hermes_agent`
would break the suite on every non-Hermes harness.

The directory convention is a soft warning, not enforcement: a file can
live anywhere as long as it carries the marker. Putting hermes_only
tests under `tests/hermes_only/` makes them easy to delete or vendor
out later.

## Fast CI runs (skip everything runtime-specific)

```bash
# Set the env var to anything that's NOT a recognized runtime name —
# the skip rule fires for every marker.
CITADEL_TEST_REQUIRED_RUNTIME=none python3 -m pytest tests/ -q
```

Or simply omit the env var — the default is identical.

## Why this exists

Before this convention was added, a test that imported `hermes_agent`
or called the `hermes` CLI would break under Codex and Factory even
though Citadel itself does not care which harness fronts it. The
hardcoded path `/Users/enterprise/Code/citadel/...` in the audit
corresponded to nothing in the actual test fixtures — but fixtures
that hardcode any user identity (`/Users/enterprise/.hermes/...`,
`home=/Users/enterprise`) break the moment a teammate runs the suite
on a Linux box.

The skip-by-default env-var gate makes every harness equivalent: zero
configuration, identical skip counts, exit code 0.

## Dependencies

`pytest >= 7` is the only test-time dependency. It is **not** declared
in `pyproject.toml` because the production `citadel` package has no use
for it. Run `python3 -m pip install pytest` once in your dev venv (or
`pip install --user pytest` if you have no venv). The test suite uses
the standard library otherwise — `tempfile`, `unittest`, `pathlib`,
`http.server`, etc.

## What's covered

- `test_workflow.py` — main Citadel workflow suite (config load → proxy →
  fleet_sync → OpenClaw + Hermes provider generation). Exercises the
  product code paths without touching any runtime-specific paths.
- `test_citadel_2026_07_02_hardening.py` — regression suite for
  Fable-audit findings F8/F14/F3/F4.
- `test_citadel_tool_translation_self.py` — OpenAI `responses` tool
  translation smoke tests (run as a script too).

None of these need a live Hermes/OpenClaw/Codex runtime today; they
exercise Citadel's serialization + policy layer against
`tempfile.TemporaryDirectory()` and a stub HTTP handler.
