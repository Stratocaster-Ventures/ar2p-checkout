"""Session guard: in CI the `ar2p` library (not on PyPI yet) must be present (Q-AR2P-DEP, ADR 007).

Several packages `importorskip("ar2p.pey")` so a local checkout without `make ar2p-link` still runs. In CI
that skip would hide the money-path tests, so it fails the run instead.
"""

from __future__ import annotations

import importlib.util
import os

import pytest


def pytest_configure(config: pytest.Config) -> None:
    if os.environ.get("CI") and importlib.util.find_spec("ar2p") is None:
        raise pytest.UsageError("CI but `ar2p` is not installed: the payment tests would skip (Q-AR2P-DEP)")
