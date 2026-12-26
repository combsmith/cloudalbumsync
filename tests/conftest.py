"""Shared fixtures: keep the suite independent of the power and network of the machine."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from cloudalbumsync import lock
from cloudalbumsync.network_cost import NetworkState
from cloudalbumsync.power import PowerState


@pytest.fixture(autouse=True)
def power_state() -> Iterator[MagicMock]:
    """Report AC power to the run gate; a test overrides it through `return_value`."""
    ac_power = PowerState(source="ac", low_power_mode="off")
    with patch("cloudalbumsync.run_gate.read_power_state", return_value=ac_power) as reader:
        yield reader


@pytest.fixture(autouse=True)
def network_state() -> Iterator[MagicMock]:
    """Report a normal connection to the run gate; a test overrides it through `return_value`."""
    normal = NetworkState(expensive=False, constrained=False)
    with patch("cloudalbumsync.run_gate.read_network_state", return_value=normal) as reader:
        yield reader


@pytest.fixture(autouse=True)
def run_slot_path(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Keep the lock shared by all configs out of the real home directory."""
    path = tmp_path_factory.mktemp("run-slot").resolve() / "conf" / lock.RUN_SLOT_PATH.name
    monkeypatch.setattr(lock, "RUN_SLOT_PATH", path)
    return path
