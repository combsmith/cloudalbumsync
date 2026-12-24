from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from cloudalbumsync.models import AppConfig, ImmichConfig, NasConfig, PhotosConfig, SpoolConfig
from cloudalbumsync.spool import build_osxphotos_command, check_disk_guard, run_spool_export
from cloudalbumsync.sync_db import BACKOFF_SECONDS, SyncStateStore

U1 = "11111111-1111-4111-8111-111111111111"


def _cfg(root: Path, *, max_gb: float = 25.0, free_min_gb: float = 0.0) -> AppConfig:
    return AppConfig(
        state_dir=root / "state",
        spool=SpoolConfig(
            dir=root / "spool", max_gb=max_gb, free_min_gb=free_min_gb, max_attempts=2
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
