from __future__ import annotations

import inspect

from cloudalbumsync import cli, health


def test_production_ledgers_enable_folder_albums() -> None:
    assert "folder_albums=True" in inspect.getsource(cli._run_bridge_phase)
    assert "folder_albums=True" in inspect.getsource(health.evaluate_health)
