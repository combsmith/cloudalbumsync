from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from cloudalbumsync import spool
from cloudalbumsync.models import (
    AppConfig,
    ImmichConfig,
    NasConfig,
    PhotosConfig,
    SpoolConfig,
    SpoolRunResult,
)
from cloudalbumsync.run_gate import RunGate
from cloudalbumsync.spool import build_osxphotos_command, check_disk_guard, run_spool_export
from cloudalbumsync.sync_db import (
    BACKOFF_SECONDS,
    SKIP_UUIDS_FILE,
    SyncStateStore,
    load_export_signatures,
)
from cloudalbumsync.transfer import run_transfer

U1 = "11111111-1111-4111-8111-111111111111"


U2 = "22222222-2222-4222-8222-222222222222"
OPEN = RunGate(mode="full")
CLOSED = RunGate(mode="pause", status="paused_user", detail="paused_until=indefinite")


def _cfg(
    root: Path, *, max_gb: float = 25.0, free_min_gb: float = 0.0, sidecar_xmp: bool = True
) -> AppConfig:
    return AppConfig(
        state_dir=root / "state",
        spool=SpoolConfig(
            dir=root / "spool",
            max_gb=max_gb,
            free_min_gb=free_min_gb,
            max_attempts=2,
            sidecar_xmp=sidecar_xmp,
        ),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/photos"),
        immich=ImmichConfig(mode="disabled"),
        photos=PhotosConfig(library_path=root / "Photos.photoslibrary"),
    )


def test_disk_guard_pauses_cleanly_on_low_space(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve(), free_min_gb=999_999.0)
    store = SyncStateStore(cfg.state_dir)
    ok, _ = check_disk_guard(cfg)
    assert ok is False
    res = run_spool_export(cfg, store)
    assert res.status == "paused_disk_guard"


def test_directory_template_replaces_only_export_by_date(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    template = "{created.year}/{created.mm}"
    custom = replace(cfg, spool=replace(cfg.spool, directory_template=template))
    with (
        patch("cloudalbumsync.spool.resolve_trusted_binary", return_value="/opt/osxphotos"),
        patch("cloudalbumsync.spool.sys.platform", "linux"),
    ):
        default_cmd = build_osxphotos_command(cfg)
        custom_cmd = build_osxphotos_command(custom)
    assert "--directory" not in default_cmd
    at = default_cmd.index("--export-by-date")
    assert custom_cmd == [*default_cmd[:at], "--directory", template, *default_cmd[at + 1 :]]


def test_build_osxphotos_command_uses_collision_proof_template(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    with (
        patch(
            "cloudalbumsync.spool.resolve_trusted_binary",
            return_value="/opt/homebrew/bin/osxphotos",
        ),
        patch("cloudalbumsync.spool.sys.platform", "linux"),
    ):
        cmd = build_osxphotos_command(cfg, dry_run=True)
    assert "{original_name}_{uuid|slice(0:8)}" in cmd
    assert "--exportdb" in cmd
    assert str(cfg.state_dir / "export.db") in cmd
    assert "--dry-run" in cmd


def test_sync_db_exponential_backoff_and_quarantine(tmp_path: Path) -> None:
    assert BACKOFF_SECONDS == (3600, 21600, 86400)
    store = SyncStateStore(tmp_path.resolve() / "state")
    t0 = 1_000_000.0
    for idx, expected_delay in enumerate((3600, 21600, 86400), start=1):
        rec = store.record_problem_strike(U1, error="stall", now_ts=t0)
        assert rec.strikes == idx
        assert rec.quarantined is False
        assert rec.next_retry_at == t0 + expected_delay
    rec4 = store.record_problem_strike(U1, error="stall", now_ts=t0)
    assert rec4.quarantined is True
    assert U1 in store.active_problem_uuids(now_ts=t0 + 999_999)
    assert store.clear_problem_assets(asset_uuid=U1) == 1
    assert store.active_problem_uuids(now_ts=t0) == []


def test_run_spool_offline_stall_does_not_penalize_uuid(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    with (
        patch("cloudalbumsync.spool.build_osxphotos_command", return_value=["/bin/true"]),
        patch(
            "cloudalbumsync.spool._run_watched_attempt", return_value=("stalled_offline", "offline")
        ),
    ):
        res = run_spool_export(cfg, store, network_probe=lambda: False)
    assert res.status == "paused_offline"
    assert store.list_problem_assets() == []


def test_run_spool_online_stall_records_strike_and_retries(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    outcomes = [("stalled_online", U1), ("ok", "")]
    mock_attempt = MagicMock(side_effect=outcomes)
    with (
        patch("cloudalbumsync.spool.build_osxphotos_command", return_value=["/bin/true"]),
        patch("cloudalbumsync.spool._run_watched_attempt", mock_attempt),
    ):
        res = run_spool_export(cfg, store, network_probe=lambda: True)
    assert res.status == "ok"
    assert res.attempts == 2
    assert len(store.list_problem_assets()) == 1


def _watch(cfg: AppConfig, seconds: float, gate: spool.GateCheck | None) -> tuple[str, str]:
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    return spool._run_watched_attempt(
        [sys.executable, "-c", f"import time; time.sleep({seconds})"],
        cfg.state_dir / "export.log",
        config=cfg,
        deadline=1e12,
        poll_interval=0.01,
        network_probe=lambda: True,
        gate=gate,
    )


def test_pause_stops_running_export_at_next_check(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    gate = MagicMock(side_effect=[OPEN, OPEN, CLOSED])
    with (
        patch.object(spool, "DISK_RECHECK_SECONDS", 0.0),
        patch.object(spool, "check_disk_guard", return_value=(True, "")),
        patch.object(
            spool, "_terminate_process_group", wraps=spool._terminate_process_group
        ) as stop,
    ):
        outcome = _watch(cfg, 30, gate)
    assert outcome == ("paused_user", "paused_until=indefinite")
    assert gate.call_count == 3
    stop.assert_called_once()
    assert stop.call_args.args[0].returncode is not None


def test_pause_wins_when_disk_guard_trips_too(tmp_path: Path) -> None:
    # `sync` goes on to the transfer after a disk pause, but not after a user pause.
    cfg = _cfg(tmp_path.resolve())
    with (
        patch.object(spool, "DISK_RECHECK_SECONDS", 0.0),
        patch.object(spool, "check_disk_guard", return_value=(False, "low")),
    ):
        assert _watch(cfg, 30, lambda: CLOSED)[0] == "paused_user"


def test_gate_waits_for_the_disk_guard_interval(tmp_path: Path) -> None:
    gate = MagicMock(return_value=CLOSED)
    assert spool.DISK_RECHECK_SECONDS == 30.0
    assert _watch(_cfg(tmp_path.resolve()), 0.1, gate) == ("ok", "")
    gate.assert_not_called()


def test_export_without_gate_is_not_stopped(tmp_path: Path) -> None:
    with patch.object(spool, "DISK_RECHECK_SECONDS", 0.0):
        assert _watch(_cfg(tmp_path.resolve()), 0.1, None) == ("ok", "")


MEDIA = "2026/a_11111111.heic"
LIVE = "2026/a_11111111.mov"
XMP = "2026/a_11111111.heic.xmp"


def _write_spool(cfg: AppConfig, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        path = cfg.spool.dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _write_export_db(cfg: AppConfig, rows: list[tuple[str, str, int | None]]) -> None:
    conn = sqlite3.connect(cfg.state_dir / "export.db")
    conn.execute("CREATE TABLE IF NOT EXISTS export_data (uuid, filepath, dest_size INTEGER)")
    conn.execute("DELETE FROM export_data")
    conn.executemany("INSERT INTO export_data VALUES (?, ?, ?)", rows)
    conn.commit()
    conn.close()


def _interrupted_export(
    cfg: AppConfig,
    store: SyncStateStore,
    files: dict[str, bytes],
    rows: list[tuple[str, str, int | None]],
) -> SpoolRunResult:
    """Run an export that leaves `files` and `rows` behind when a pause stops it."""
    snapshot = {
        uid: {"mod_ts": 100.0, "original_filename": "a.heic", "date": "2026-01-01"}
        for uid in (U1, U2)
    }
    (cfg.state_dir / "photos_snapshot.json").write_text(json.dumps(snapshot), encoding="utf-8")

    def attempt(*_args: object, **_kwargs: object) -> tuple[str, str]:
        _write_spool(cfg, files)
        _write_export_db(cfg, rows)
        return "paused_user", CLOSED.detail

    with (
        patch.object(spool, "build_osxphotos_command", return_value=["/bin/true"]),
        patch.object(spool, "_run_watched_attempt", side_effect=attempt),
    ):
        return run_spool_export(cfg, store, gate=lambda: CLOSED)


def _nas(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
    marker = json.dumps({"library_uuid": "LIB"}) if "cat " in cmd[-1] else ""
    return subprocess.CompletedProcess(cmd, 0, stdout=marker, stderr="")


def test_finished_files_survive_pause_and_are_not_downloaded_again(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    res = _interrupted_export(
        cfg,
        store,
        {MEDIA: b"photo", LIVE: b"video", XMP: b"<x/>", "2026/b_22222222.heic": b"hal"},
        [(U1, MEDIA, 5), (U1, LIVE, 5), (U1, XMP, 4)],
    )
    assert (res.status, res.attempts, res.detail) == ("paused_user", 1, CLOSED.detail)
    assert set(load_export_signatures(cfg.state_dir)) == {MEDIA, LIVE, XMP}
    assert (cfg.spool.dir / MEDIA).exists()  # a pause stop prunes nothing (ADR-0001)
    assert store.synced_count() == 0

    with (
        patch("cloudalbumsync.transfer.resolve_trusted_binary", side_effect=lambda n, **_: n),
        patch("cloudalbumsync.transfer.maybe_backup_export_db", return_value="skipped"),
    ):
        run_transfer(cfg, store, library_uuid="LIB", runner=_nas)
    assert (cfg.state_dir / SKIP_UUIDS_FILE).read_text(encoding="utf-8").split() == [U1]
    assert not (cfg.spool.dir / MEDIA).exists()
    assert (cfg.spool.dir / "2026/b_22222222.heic").exists()


@pytest.mark.parametrize(
    ("files", "rows"),
    [
        pytest.param(
            {MEDIA: b"hal", XMP: b"<x/>"},
            [(U1, MEDIA, 5), (U1, XMP, 4)],
            id="re-export-half-copied",
        ),
        pytest.param({MEDIA: b"photo"}, [(U1, MEDIA, 5)], id="live-video-and-sidecar-missing"),
        pytest.param(
            {MEDIA: b"photo", XMP: b"<x"}, [(U1, MEDIA, 5), (U1, XMP, None)], id="sidecar-started"
        ),
    ],
)
def test_unfinished_asset_is_not_bound_after_pause(
    tmp_path: Path, files: dict[str, bytes], rows: list[tuple[str, str, int | None]]
) -> None:
    cfg = _cfg(tmp_path.resolve())
    _interrupted_export(cfg, SyncStateStore(cfg.state_dir), files, rows)
    assert load_export_signatures(cfg.state_dir) == {}


def test_finished_file_is_bound_when_sidecars_are_disabled(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve(), sidecar_xmp=False)
    _interrupted_export(
        cfg, SyncStateStore(cfg.state_dir), {MEDIA: b"photo"}, [(U1, MEDIA, 5), ("bad", "x", 1)]
    )
    assert set(load_export_signatures(cfg.state_dir)) == {MEDIA}


def test_unreadable_export_db_binds_nothing_after_pause(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    (cfg.state_dir / "export.db").write_bytes(b"not a database")
    assert spool._load_finished_relpath_map(cfg) == {}
    (cfg.state_dir / "export.db").unlink()
    assert spool._load_finished_relpath_map(cfg) == {}
    conn = sqlite3.connect(cfg.state_dir / "export.db")  # no recorded sizes to verify against
    conn.execute("CREATE TABLE export_data (uuid, filepath)")
    conn.execute("INSERT INTO export_data VALUES (?, ?)", (U1, MEDIA))
    conn.commit()
    conn.close()
    assert spool._load_finished_relpath_map(cfg) == {}
    assert store.synced_count() == 0


@pytest.mark.parametrize("bad_size", ["5", True, 5.0, None])
def test_non_integer_dest_size_is_not_bound_after_pause(tmp_path: Path, bad_size: object) -> None:
    cfg = _cfg(tmp_path.resolve(), sidecar_xmp=False)
    path = cfg.spool.dir / MEDIA
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"photo")
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(cfg.state_dir / "export.db")
    conn.execute("CREATE TABLE export_data (uuid, filepath, dest_size)")
    conn.execute("INSERT INTO export_data VALUES (?, ?, ?)", (U1, MEDIA, bad_size))
    conn.commit()
    conn.close()
    assert spool._load_finished_relpath_map(cfg) == {}
