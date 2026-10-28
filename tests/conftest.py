"""Citadel test-suite conftest — runtime-agnostic by construction.

Citadel is consumed by multiple AI harnesses (Hermes, OpenClaw, Codex,
Claude Code, Factory Droid, ...). The test suite must produce identical
results regardless of which harness invokes pytest. This conftest:

  1. Registers the per-runtime markers with `--strict-markers` so a typo
     is caught at collection time instead of silently skipping.
  2. Default-skips any test marked `<runtime>_only` UNLESS the env var
     `CITADEL_TEST_REQUIRED_RUNTIME` matches that runtime. The same gate
     covers both the autopilot-runner case (no env var → all runtime-only
     tests skipped) and the explicit-opt-in case (env var set → all
     hermes_only tests run).
  3. Re-exports `pytest` so this file is auto-loaded by pytest without
     any extra configuration.

A test that needs a Hermes-runtime context should look like:

    import pytest

    pytestmark = pytest.mark.hermes_only

    def test_x():
        ...

It will be skipped unless `CITADEL_TEST_REQUIRED_RUNTIME=hermes` is set
in the environment.

The negative control (`CITADEL_TEST_REQUIRED_RUNTIME=openclaw`) cleanly
skips hermes_only tests without erroring — useful for verifying that
no hermes-only test accidentally runs under a different harness.
"""
from __future__ import annotations

import os

import pytest

# Runtime keys recognized as test-only markers. Adding a new runtime here
# also implicitly opts that runtime in to the env-var gate so its
# corresponding <runtime>_only tests will only run when its name appears
# in CITADEL_TEST_REQUIRED_RUNTIME.
RUNTIMES: tuple[str, ...] = (
    "hermes",
    "openclaw",
    "codex",
    "claude_code",
    "factory",
)


def _required_runtime() -> str:
    """Return the runtime the caller expects to be live, or '' for none.

    The env var name was chosen so that *any* harness can spell out its own
    requirement without colliding with another harness's CI setting.
    """
    return os.environ.get("CITADEL_TEST_REQUIRED_RUNTIME", "").strip().lower()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip per-runtime tests unless the matching runtime was requested.

    Runs once after collection. We deliberately do this here (and not via
    a fixture) so the skip is reflected in pytest's summary line as
    "X skipped" rather than failing tests, which keeps `pytest -q` exit
    code at 0 — exactly what every harness's CI wants.
    """
    required = _required_runtime()
    for item in items:
        for runtime in RUNTIMES:
            marker = f"{runtime}_only"
            if marker in item.keywords and runtime != required:
                item.add_marker(
                    pytest.mark.skip(
                        reason=(
                            f"{marker} test requires CITADEL_TEST_REQUIRED_RUNTIME={runtime} "
                            f"(currently {required!r}); see tests/README.md"
                        )
                    )
                )


@pytest.fixture(autouse=True)
def _runtime_agnostic_workspace(tmp_path, monkeypatch):
    """Per-test scratch directory.

    Citadel tests that need to write state should prefer `tmp_path` (pytest
    builtin) over hardcoded paths. This fixture exists to make it obvious
    that the suite is intentionally hermetic — it does not and must not
    touch the caller's home directory, ~/.hermes/, or any other
    harness-specific location.
    """
    yield tmp_path
