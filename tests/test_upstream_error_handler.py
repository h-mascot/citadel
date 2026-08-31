"""Regression tests for Citadel's generic upstream-error path."""
from __future__ import annotations

import inspect

from lmo import server


def test_responses_proxy_uses_the_defined_upstream_classifier():
    """A timeout must not call the removed classifier name."""
    source = inspect.getsource(server.LMOHandler._proxy_responses)
    assert "_classify_upstream_exception(exc" in source
    assert "_classify_upstream_error" not in source


def test_timeout_classifier_returns_retryable_504():
    classified = server._classify_upstream_exception(TimeoutError("upstream stalled"))
    assert classified["status"] == 504
    assert classified["error_type"] == "upstream_timeout"
    assert classified["retryable"] is True
