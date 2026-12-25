from __future__ import annotations

import inspect
import time
from pathlib import Path

import pytest

from cloudalbumsync import mcp_server
from cloudalbumsync.models import AppConfig, ImmichConfig, NasConfig, PhotosConfig, SpoolConfig
from cloudalbumsync.pause import PAUSE_STATE_FILE, save_pause


def test_mcp_server_sandbox_tools_and_sanitization(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLOUDALBUMSYNC_SANDBOX", "1")
    health = mcp_server.get_health_status()
    assert health["sandbox"] is True
    assert health["overall"] == "ok"

    doctor = mcp_server.get_doctor_report()
    assert doctor["sandbox"] is True

    spool = mcp_server.get_spool_summary()
    assert spool["layer"] == "spool"

    problems = mcp_server.get_problem_assets()
    assert len(problems) == 1
    assert "<UUID>" in str(problems[0]["uuid"])

    entries = mcp_server.get_recent_ledger_entries(limit=1)
    assert len(entries) == 1


def test_mcp_server_builds_stdio_fastmcp_with_zero_path_params() -> None:
    pytest.importorskip("mcp")
    server = mcp_server.build_mcp_server()
    assert server is not None
    # Verify public helper signatures expose no filesystem path arguments.
    for fn in (
        mcp_server.get_health_status,
        mcp_server.get_doctor_report,
        mcp_server.get_spool_summary,
        mcp_server.get_problem_assets,
        mcp_server.get_recent_ledger_entries,
    ):
        params = list(inspect.signature(fn).parameters)
        expected = ["limit"] if fn is mcp_server.get_recent_ledger_entries else []
        assert params == expected


def test_health_status_shows_active_pause(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("CLOUDALBUMSYNC_SANDBOX", raising=False)
    root = tmp_path.resolve()
    cfg = AppConfig(
        state_dir=root / "state",
        spool=SpoolConfig(dir=root / "spool"),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/photos"),
        immich=ImmichConfig(mode="disabled"),
        photos=PhotosConfig(library_path=root / "Photos.photoslibrary"),
    )
    monkeypatch.setattr(mcp_server, "load_config", lambda: cfg)
    pause = save_pause(cfg.state_dir, now_ts=time.time(), hours=2, reason="trip\u202e " + "x" * 300)
    saved = (cfg.state_dir / PAUSE_STATE_FILE).read_bytes()
    until = pause.to_dict()["paused_until"]

    health = mcp_server.get_health_status()
    assert health["checks"]["pause"]["paused_until"] == until
    assert health["checks"]["pause"]["reason"].startswith("trip x")
    freshness = next(row for row in health["layers"] if row["layer"] == "freshness")
    assert freshness["summary"].startswith(f"paused_until={until}; ")
    assert (cfg.state_dir / PAUSE_STATE_FILE).read_bytes() == saved
