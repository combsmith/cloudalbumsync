from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from cloudalbumsync.exceptions import RemoteLibraryMismatchError, SkipListAbortError
from cloudalbumsync.models import (
    AppConfig,
    ImmichConfig,
    NasConfig,
    PhotosConfig,
    SpoolConfig,
    SyncedAssetRecord,
)
from cloudalbumsync.spool import record_export_signatures
from cloudalbumsync.sync_db import (
    SKIP_UUIDS_FILE,
    SyncStateStore,
    asset_signature,
    load_current_signatures,
    load_export_signatures,
    save_export_signatures,
)
from cloudalbumsync.transfer import (
    build_rsync_cmd,
    capture_spool_manifest,
    load_completed_export_records,
    maybe_backup_export_db,
    prune_verified_spool_files,
    run_transfer,
    verify_remote_library_marker,
)

U1 = "11111111-1111-4111-8111-111111111111"
LIB_UUID = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"


def _cfg(root: Path, *, min_free_backup_bytes: int = 1) -> AppConfig:
    spool = root / "spool"
    state = root / "state"
    spool.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    return AppConfig(
        state_dir=state,
        spool=SpoolConfig(dir=spool),
        nas=NasConfig(
            host="nas.example.invalid",
            user="photos-sync",
            remote_path="/volume1/photos/cas",
            min_free_backup_bytes=min_free_backup_bytes,
            db_backup_retry_delay_seconds=1,
        ),
        immich=ImmichConfig(mode="disabled"),
        photos=PhotosConfig(library_path=root / "Photos.photoslibrary"),
    )


def _create_export_db(db_path: Path, rows: list[tuple[str, str, str]]) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE export_data (uuid TEXT, filepath TEXT, export_info TEXT)")
    conn.executemany("INSERT INTO export_data VALUES (?, ?, ?)", rows)
    conn.commit()
    conn.close()


def test_build_rsync_cmd_uses_openrsync_flags_only(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    with (
        patch(
            "cloudalbumsync.transfer.resolve_trusted_binary", side_effect=lambda n: f"/usr/bin/{n}"
        ),
        patch("cloudalbumsync.transfer.sys.platform", "linux"),
    ):
        cmd = build_rsync_cmd(cfg, cfg.spool.dir, cfg.nas.remote_path)
    joined = " ".join(cmd)
    assert "--info" not in joined
    assert "--no-perms" not in joined
    assert "BatchMode=yes" in joined
    assert "StrictHostKeyChecking=yes" in joined
    assert "--exclude=.DS_Store" in joined


def test_skip_list_abort_leaves_spool_untouched(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    store.upsert_synced_assets(
        [
            SyncedAssetRecord(
                uuid=U1,
                apple_mod_ts=10.0,
                metadata_sig="sig-1",
                exported_relpaths=("2026/12/IMG_0001_11111111.heic",),
                synced_at=10.0,
            )
        ]
    )
    media = cfg.spool.dir / "2026" / "12" / "IMG_0001_11111111.heic"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"photo-bytes")
    _create_export_db(cfg.state_dir / "export.db", [])

    def ok_runner(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

    with (
        patch(
            "cloudalbumsync.transfer.resolve_trusted_binary", side_effect=lambda n: f"/usr/bin/{n}"
        ),
        pytest.raises(SkipListAbortError, match="zero rows"),
    ):
        run_transfer(cfg, store, library_uuid=LIB_UUID, runner=ok_runner)
    assert media.exists()


def test_pre_manifest_prune_keeps_file_modified_mid_rsync(tmp_path: Path) -> None:
    spool = tmp_path.resolve() / "spool"
    unchanged = spool / "2026" / "a.heic"
    changed = spool / "2026" / "b.heic"
    unchanged.parent.mkdir(parents=True)
    unchanged.write_bytes(b"aaa")
    changed.write_bytes(b"bbb")

    manifest = capture_spool_manifest(spool)
    changed.write_bytes(b"bbb-updated-mid-transfer")
    pruned, kept = prune_verified_spool_files(spool, manifest)
    assert pruned == 1
    assert kept == 1
    assert not unchanged.exists()
    assert changed.exists()


def test_transfer_updates_dynamic_skip_list_and_prunes_then_backs_up_db(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    media = cfg.spool.dir / "2026" / "IMG_0001_11111111.heic"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"photo")
    _create_export_db(
        cfg.state_dir / "export.db",
        [(U1, str(media), json.dumps({"mod_ts": 100.0, "sig": "abc"}))],
    )
    (cfg.state_dir / "photos_snapshot.json").write_text(
        json.dumps(
            {U1: {"original_filename": "IMG_0001.heic", "date": "2026-01-01", "mod_ts": 100.0}}
        ),
        encoding="utf-8",
    )
    sig = asset_signature("IMG_0001.heic", "2026-01-01")
    record_export_signatures(
        cfg.state_dir,
        cfg.spool.dir,
        pre_manifest={},
        pre_signatures={U1: (100.0, sig)},
    )
    ok_runner = MagicMock(
        return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
    )
    with patch(
        "cloudalbumsync.transfer.resolve_trusted_binary", side_effect=lambda n: f"/usr/bin/{n}"
    ):
        res = run_transfer(
            cfg, store, library_uuid=LIB_UUID, runner=ok_runner, sleeper=lambda _: None
        )

    assert res.status == "ok"
    assert res.files_pruned == 1
    assert res.synced_uuids_updated == 1
    assert res.db_backup_status == "ok"
    assert not media.exists()
    assert load_export_signatures(cfg.state_dir) == {}
    assert U1 in (cfg.state_dir / SKIP_UUIDS_FILE).read_text(encoding="utf-8")

    # Signature change automatically drops UUID out of dynamic skip list for re-export!
    assert store.compute_skip_uuids({U1: (100.0, sig)}) == [U1]
    assert store.compute_skip_uuids({U1: (101.0, sig)}) == []
    # Fail closed: no current signature (or none supplied) means nothing is skipped.
    assert store.compute_skip_uuids() == []
    assert store.compute_skip_uuids({}) == []
    assert load_current_signatures(cfg.state_dir)[U1] == (100.0, sig)
    (cfg.state_dir / "photos_snapshot.json").write_text("[]", encoding="utf-8")
    assert load_current_signatures(cfg.state_dir) == {}
    (cfg.state_dir / "photos_snapshot.json").write_text("{bad", encoding="utf-8")
    assert load_current_signatures(cfg.state_dir) == {}


def test_transfer_binds_export_time_signature_and_counts_mid_rsync_change(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    media = cfg.spool.dir / "2026" / "IMG_0001_11111111.heic"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"v1")
    _create_export_db(cfg.state_dir / "export.db", [(U1, str(media), "{}")])
    sig_a = asset_signature("IMG_0001.heic", "2026-01-01")
    record_export_signatures(
        cfg.state_dir, cfg.spool.dir, pre_manifest={}, pre_signatures={U1: (100.0, sig_a)}
    )
    # Photos is edited to version B before transfer runs.
    (cfg.state_dir / "photos_snapshot.json").write_text(
        json.dumps(
            {U1: {"original_filename": "IMG_0001.heic", "date": "2026-01-01", "mod_ts": 200.0}}
        ),
        encoding="utf-8",
    )
    ok_runner = MagicMock(
        return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
    )
    with patch(
        "cloudalbumsync.transfer.resolve_trusted_binary", side_effect=lambda n: f"/usr/bin/{n}"
    ):
        res = run_transfer(
            cfg, store, library_uuid=LIB_UUID, runner=ok_runner, sleeper=lambda _: None
        )
    assert res.files_pruned == 1
    assert store.list_synced()[U1].apple_mod_ts == 100.0
    assert (cfg.state_dir / SKIP_UUIDS_FILE).read_text(encoding="utf-8").strip() == ""

    # Unbound spool file transfers and prunes without becoming skip-eligible.
    media.parent.mkdir(parents=True, exist_ok=True)
    media.write_bytes(b"unbound")
    save_export_signatures(cfg.state_dir, {})
    with patch(
        "cloudalbumsync.transfer.resolve_trusted_binary", side_effect=lambda n: f"/usr/bin/{n}"
    ):
        res_unbound = run_transfer(
            cfg, store, library_uuid=LIB_UUID, runner=ok_runner, sleeper=lambda _: None
        )
    assert res_unbound.files_pruned == 1
    assert store.list_synced()[U1].metadata_sig == ""
    assert store.compute_skip_uuids({U1: (200.0, sig_a)}) == []

    # Mid-rsync mutation is counted in files_kept_changed and retained on disk.
    media.parent.mkdir(parents=True, exist_ok=True)
    media.write_bytes(b"orig")

    def mutate_during_rsync(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if cmd[0].endswith("rsync"):
            media.write_bytes(b"mutated-mid-transfer")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    with patch(
        "cloudalbumsync.transfer.resolve_trusted_binary", side_effect=lambda n: f"/usr/bin/{n}"
    ):
        res_changed = run_transfer(
            cfg, store, library_uuid=LIB_UUID, runner=mutate_during_rsync, sleeper=lambda _: None
        )
    assert res_changed.files_pruned == 0
    assert res_changed.files_kept_changed == 1
    assert media.exists()


def test_export_records_use_real_osxphotos_columns(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    conn = sqlite3.connect(cfg.state_dir / "export.db")
    conn.execute(
        "CREATE TABLE export_data (id INTEGER PRIMARY KEY, filepath_normalized TEXT, "
        "filepath TEXT, uuid TEXT, src_mtime REAL, digest TEXT)"
    )
    conn.execute(
        "INSERT INTO export_data (filepath_normalized, filepath, uuid) VALUES (?, ?, ?)",
        ("2026/a.heic", "2026/a.heic", U1),
    )
    conn.commit()
    conn.close()
    recs = load_completed_export_records(
        cfg.state_dir / "export.db", cfg.spool.dir, {"2026/a.heic"}, {U1: (5.0, "s")}
    )
    assert [(r.uuid, r.apple_mod_ts, r.metadata_sig) for r in recs] == [(U1, 5.0, "s")]


def test_verify_remote_library_marker_rejects_other_library(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    responses = [
        subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
        subprocess.CompletedProcess(
            args=[], returncode=0, stdout='{"library_uuid": "OTHER-LIB"}', stderr=""
        ),
    ]
    with (
        patch(
            "cloudalbumsync.transfer.resolve_trusted_binary", side_effect=lambda n: f"/usr/bin/{n}"
        ),
        pytest.raises(RemoteLibraryMismatchError),
    ):
        verify_remote_library_marker(cfg, LIB_UUID, runner=MagicMock(side_effect=responses))

    # dry_run must not initialize .cas-library.json remotely when missing.
    dry_runner = MagicMock(
        side_effect=[
            subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
            subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr=""),
        ]
    )
    with patch(
        "cloudalbumsync.transfer.resolve_trusted_binary", side_effect=lambda n: f"/usr/bin/{n}"
    ):
        verify_remote_library_marker(cfg, LIB_UUID, dry_run=True, runner=dry_runner)
    assert dry_runner.call_count == 2


def test_maybe_backup_export_db_defers_on_low_disk(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve(), min_free_backup_bytes=10**18)
    _create_export_db(cfg.state_dir / "export.db", [(U1, "2026/a.heic", "{}")])
    assert maybe_backup_export_db(cfg, LIB_UUID) == "deferred_low_disk"
