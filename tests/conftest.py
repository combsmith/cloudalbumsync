"""Shared fixtures: keep the suite independent of the power state of the machine running it."""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest

from cloudalbumsync.power import PowerState


@pytest.fixture(autouse=True)
def power_state() -> Iterator[MagicMock]:
    """Report AC power to the run gate; a test overrides it through `return_value`."""
    ac_power = PowerState(source="ac", low_power_mode="off")
    with patch("cloudalbumsync.run_gate.read_power_state", return_value=ac_power) as reader:
        yield reader
