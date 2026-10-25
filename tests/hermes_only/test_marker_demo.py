"""Fixture-test for the runtime-skip hook in tests/conftest.py.

This module exists to PROVE that the hermes_only marker, the
CITADEL_TEST_REQUIRED_RUNTIME env var, and pytest.ini's --strict-markers
all wire together correctly. If the hook works, the default pytest run
should skip this module and the three verification scenarios in
tests/README.md should all return exit 0 (with or without
hermes_only tests passing).

If any of these tests starts being collected without the marker you
expect, the harness-portability contract is broken.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.hermes_only


def test_default_runtime_skips_hermes_only_under_default():
    """Sanity probe: this test must be skipped by the collection-modifier
    hook UNLESS CITADEL_TEST_REQUIRED_RUNTIME=hermes is set in the env.

    The assertion only fires when the test is actually collected; under
    the default run the conftest hook tags it with a skip marker first.
    """
    import os
    assert os.environ.get("CITADEL_TEST_REQUIRED_RUNTIME", "").strip().lower() == "hermes", (
        "This test should only be reached when CITADEL_TEST_REQUIRED_RUNTIME=hermes; "
        "otherwise the conftest hook in tests/conftest.py would have skipped it."
    )
