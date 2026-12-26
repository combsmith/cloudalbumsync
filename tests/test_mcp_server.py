from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cloudalbumsync import mcp_server
from cloudalbumsync.health import run_doctor
from cloudalbumsync.models import (
    AppConfig,
    DriftExample,
    ImmichConfig,
    NasConfig,
    PhotosConfig,
    RemoteDriftResult,
    RemoteProbeResult,
    SidecarCheckResult,
    SpoolConfig,
)
from cloudalbumsync.pause import PAUSE_STATE_FILE, save_pause
from cloudalbumsync.remediation import HINTS
from cloudalbumsync.remote_probe import REMOTE_PROBE_FILE, save_probe
from cloudalbumsync.tcc_identity import (
    BASELINE_FILE,
    CaptureStatus,
    IdentityCapture,
    InterpreterIdentity,
    save_baseline,
)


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

    states = mcp_server.list_profile_states()
    assert states == [{"name": "default", "overall": "ok"}, {"name": "archive", "overall": "ok"}]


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
        mcp_server.list_profile_states,
    ):
        params = list(inspect.signature(fn).parameters)
        expected = ["limit"] if fn is mcp_server.get_recent_ledger_entries else []
        assert params == expected


def test_mcp_registers_the_profile_list_without_parameters() -> None:
    pytest.importorskip("mcp")
    tools = {tool.name: tool for tool in asyncio.run(mcp_server.build_mcp_server().list_tools())}
    assert tools["cas_list_profiles"].inputSchema["properties"] == {}


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def test_mcp_doctor_reports_drift_redacted_untruncated_and_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLOUDALBUMSYNC_SANDBOX", raising=False)
    root = tmp_path.resolve()
    cfg = AppConfig(
        state_dir=root / "state",
        spool=SpoolConfig(dir=root / "spool"),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/photos"),
        immich=ImmichConfig(mode="disabled"),
        photos=PhotosConfig(library_path=root / "Photos.photoslibrary"),
    )
    old = InterpreterIdentity(
        executable="/Users/" + "alice/.pyenv/versions/3.12.8/bin/python3.12",
        python_version="3.12.8",
        app_executable="",
        cdhash="0a" * 20,
        designated_requirement='identifier "org.python.python"',
        team_id="",
    )
    cellar = "/opt/homebrew/Cellar/python@3.13/3.13.1"
    new = replace(
        old,
        executable=f"{cellar}/bin/python3.13",
        app_executable="/Users/" + "alice/Python.app/Contents/MacOS/Python",
    )
    capture = IdentityCapture(status=CaptureStatus.AVAILABLE, identity=new, reason="")
    with (
        patch("cloudalbumsync.mcp_server.load_config", return_value=cfg),
        patch("cloudalbumsync.tcc_identity.capture_identity", return_value=capture),
        patch("cloudalbumsync.health.check_osxphotos_cli", return_value="0.70.0"),
        patch(
            "cloudalbumsync.health.verify_photos_library_schema",
            return_value={"asset_count": 3, "library_uuid": "LIB"},
        ),
    ):
        mcp_server.get_doctor_report()
        mcp_server.get_health_status()
        assert not (cfg.state_dir / BASELINE_FILE).exists()

        saved = save_baseline(cfg.state_dir, old)
        before = saved.read_bytes()
        check = mcp_server.get_doctor_report()["checks"]["tcc_identity"]
        assert mcp_server.get_health_status()["overall"] == "warn"
        raw = run_doctor(cfg)["checks"]["tcc_identity"]
    assert saved.read_bytes() == before
    assert check["status"] == "WARN"
    assert check["old_path"] == "/Users/<USER>/.pyenv/versions/3.12.8/bin/python3.12"
    assert check["new_path"] == new.executable
    assert check["binaries"][1] == "/Users/<USER>/Python.app/Contents/MacOS/Python"
    assert check["steps"] == raw["steps"]
    assert check["summary"] == raw["summary"]
    assert not any("alice" in text or "\u2026" in text for text in _strings(check))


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


def test_doctor_report_shows_the_saved_probe_without_ssh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("CLOUDALBUMSYNC_SANDBOX", raising=False)
    root = tmp_path.resolve()
    cfg = AppConfig(
        state_dir=root / "state",
        spool=SpoolConfig(dir=root / "spool"),
        nas=NasConfig(host="mount", user="Immich", remote_path="/volume1/photos"),
        immich=ImmichConfig(mode="disabled"),
        photos=PhotosConfig(library_path=root / "Photos.photoslibrary"),
    )
    monkeypatch.setattr(mcp_server, "load_config", lambda: cfg)
    drift = RemoteDriftResult(
        state="drift",
        checked=3,
        examples=(DriftExample("sidecar_changed", "2024/07/05/Anna.heic.xmp"),),
        sidecars=SidecarCheckResult("changed", checked=3, changed=1),
    )
    result = RemoteProbeResult(state="ok", reachable=True, drift=drift)
    with (
        patch("cloudalbumsync.health.check_osxphotos_cli", return_value="0.70.0"),
        patch(
            "cloudalbumsync.health.verify_photos_library_schema",
            return_value={"asset_count": 3, "library_uuid": "LIB"},
        ),
        patch(
            "cloudalbumsync.remote_probe.run_remote_readonly",
            side_effect=AssertionError("no SSH allowed"),
        ),
    ):
        missing = mcp_server.get_doctor_report()["checks"]["last_nas_probe"]
        assert missing == {"state": "not_available"}
        save_probe(cfg.state_dir, result, now_ts=time.time() - 3600)
        saved = (cfg.state_dir / REMOTE_PROBE_FILE).read_bytes()
        report = mcp_server.get_doctor_report()
    last = report["checks"]["last_nas_probe"]
    assert last["age_seconds"] == pytest.approx(3600, abs=60)
    assert last["drift"]["sidecars"] == {
        "state": "changed",
        "checked": 3,
        "changed": 1,
        "not_verified": 0,
    }
    key = "drift.sidecar_changed"
    assert last["hints"] == [{"finding": key, "hint": HINTS[key]}]
    assert "Anna" not in str(report)
    assert (cfg.state_dir / REMOTE_PROBE_FILE).read_bytes() == saved
