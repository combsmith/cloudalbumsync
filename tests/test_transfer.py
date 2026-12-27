from __future__ import annotations

import hashlib
import json
import shlex
import sqlite3
import subprocess
import time
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cloudalbumsync.exceptions import (
    RemoteLibraryMismatchError,
    SkipListAbortError,
    TransferError,
)
from cloudalbumsync.models import (
    AppConfig,
    FileExpectation,
    ImmichConfig,
    NasConfig,
    PhotosConfig,
    SpoolConfig,
    SyncedAssetRecord,
    TransferRunResult,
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
    LAST_BACKUP_STAMP,
    MARKER_FILENAME,
    build_file_expectations,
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


def _healthy_nas(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
    """Every command succeeds, except that the library marker does not exist yet."""
    returncode = 1 if cmd[-1].startswith("cat ") else 0
    return subprocess.CompletedProcess(args=cmd, returncode=returncode, stdout="", stderr="")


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

    with (
        patch(
            "cloudalbumsync.transfer.resolve_trusted_binary", side_effect=lambda n: f"/usr/bin/{n}"
        ),
        pytest.raises(SkipListAbortError, match="zero rows"),
    ):
        run_transfer(cfg, store, library_uuid=LIB_UUID, runner=FakeNas())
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
    ok_runner = FakeNas()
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
    ok_runner = FakeNas()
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
        return ok_runner(cmd, **_kw)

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
            # readlink (physical path), two parent markers (missing), then the subfolder listing.
            subprocess.CompletedProcess(
                args=[], returncode=0, stdout="/volume1/photos/cas\n", stderr=""
            ),
            subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr=""),
            subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr=""),
            subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
        ]
    )
    with patch(
        "cloudalbumsync.transfer.resolve_trusted_binary", side_effect=lambda n: f"/usr/bin/{n}"
    ):
        verify_remote_library_marker(cfg, LIB_UUID, dry_run=True, runner=dry_runner)
    assert dry_runner.call_count == 6
    assert not any("tee" in call.args[0][-1] for call in dry_runner.call_args_list)


def test_maybe_backup_export_db_defers_on_low_disk(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve(), min_free_backup_bytes=10**18)
    _create_export_db(cfg.state_dir / "export.db", [(U1, "2026/a.heic", "{}")])
    assert maybe_backup_export_db(cfg, LIB_UUID) == "deferred_low_disk"


# --- file_expectations (issue #32) -------------------------------------------------------------

U2 = "22222222-2222-4222-8222-222222222222"
OWN_DIR = "/volume1/photos/cas"


def _marker(library_uuid: str) -> str:
    return json.dumps({"library_uuid": library_uuid, "created_at": 1.0})


def _ok_runner() -> FakeNas:
    return FakeNas({OWN_DIR: _marker(LIB_UUID)})


def _run(cfg: AppConfig, store: SyncStateStore, **kwargs: Any) -> TransferRunResult:
    kwargs.setdefault("runner", _ok_runner())
    with patch(
        "cloudalbumsync.transfer.resolve_trusted_binary", side_effect=lambda n: f"/usr/bin/{n}"
    ):
        return run_transfer(cfg, store, library_uuid=LIB_UUID, sleeper=lambda _: None, **kwargs)


def _spool_asset(cfg: AppConfig, names: dict[str, bytes]) -> dict[str, Path]:
    out: dict[str, Path] = {}
    for rel, data in names.items():
        path = cfg.spool.dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        out[rel] = path
    return out


def test_transfer_records_file_expectations_with_xmp_hash(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    xmp_bytes = b"<x:xmpmeta>\r\n\xef\xbb\xbfcaf\xc3\xa9</x:xmpmeta>"
    files = _spool_asset(
        cfg,
        {
            "2026/IMG_0001_11111111.heic": b"photo-bytes",
            "2026/IMG_0001_11111111.heic.XMP": xmp_bytes,
        },
    )
    stats = {rel: p.stat() for rel, p in files.items()}
    _create_export_db(cfg.state_dir / "export.db", [(U1, str(p), "{}") for p in files.values()])

    before = time.time()
    res = _run(cfg, store)
    assert res.status == "ok"
    assert res.files_pruned == 2

    exp = store.list_file_expectations()
    assert set(exp) == set(files)
    media = exp["2026/IMG_0001_11111111.heic"]
    sidecar = exp["2026/IMG_0001_11111111.heic.XMP"]
    for rel, row in exp.items():
        assert row.relpath == rel
        assert row.uuid == U1
        assert row.st_size == stats[rel].st_size
        assert row.st_mtime_ns == stats[rel].st_mtime_ns
        assert row.recorded_at >= before
    assert media.xmp_sha256 is None
    assert sidecar.xmp_sha256 == hashlib.sha256(xmp_bytes).hexdigest()
    # Read-only stores see the same committed rows.
    assert SyncStateStore(cfg.state_dir, read_only=True).list_file_expectations() == exp


def test_expectation_write_failure_prunes_nothing(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    files = _spool_asset(cfg, {"2026/a_11111111.heic": b"a", "2026/a_11111111.heic.xmp": b"x"})
    _create_export_db(cfg.state_dir / "export.db", [(U1, str(p), "{}") for p in files.values()])
    with (
        patch.object(
            SyncStateStore,
            "replace_file_expectations",
            side_effect=sqlite3.OperationalError("disk I/O error"),
        ),
        pytest.raises(sqlite3.OperationalError),
    ):
        _run(cfg, store)
    assert all(p.exists() for p in files.values())
    assert store.list_file_expectations() == {}


def test_no_expectations_for_changed_or_incomplete_assets(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    files = _spool_asset(
        cfg,
        {
            "2026/a_11111111.heic": b"a",
            "2026/a_11111111.heic.xmp": b"x",
            "2026/b_22222222.heic": b"b",
        },
    )
    _create_export_db(
        cfg.state_dir / "export.db",
        [
            (U1, str(files["2026/a_11111111.heic"]), "{}"),
            (U1, str(files["2026/a_11111111.heic.xmp"]), "{}"),
            (U2, str(files["2026/b_22222222.heic"]), "{}"),
            # U2's second component never reached the spool: asset is incomplete.
            (U2, str(cfg.spool.dir / "2026" / "b_22222222.mov"), "{}"),
        ],
    )

    nas = FakeNas({OWN_DIR: _marker(LIB_UUID)})

    def mutate_during_rsync(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if cmd[0].endswith("rsync"):
            files["2026/a_11111111.heic.xmp"].write_bytes(b"edited-mid-transfer")
        return nas(cmd, **_kw)

    res = _run(cfg, store, runner=mutate_during_rsync)
    assert res.files_pruned == 0
    assert store.list_file_expectations() == {}


def test_retransfer_replaces_all_rows_for_asset(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    first = _spool_asset(cfg, {"2026/old_11111111.heic": b"v1", "2026/old_11111111.xmp": b"x1"})
    _create_export_db(cfg.state_dir / "export.db", [(U1, str(p), "{}") for p in first.values()])
    _run(cfg, store)
    assert set(store.list_file_expectations()) == set(first)

    (cfg.state_dir / "export.db").unlink()
    second = _spool_asset(cfg, {"2026/new_11111111.heic": b"v2", "2026/new_11111111.xmp": b"x2"})
    _create_export_db(cfg.state_dir / "export.db", [(U1, str(p), "{}") for p in second.values()])
    _run(cfg, store)

    exp = store.list_file_expectations()
    assert set(exp) == set(second)
    assert exp["2026/new_11111111.xmp"].xmp_sha256 == hashlib.sha256(b"x2").hexdigest()


def test_replace_file_expectations_is_atomic_per_uuid(tmp_path: Path) -> None:
    store = SyncStateStore(tmp_path / "state")
    assert store.replace_file_expectations([]) == 0
    rows = [
        FileExpectation("a.heic", U1, 1, 10, None, 1.0),
        FileExpectation("a.xmp", U1, 2, 20, "aa", 1.0),
        FileExpectation("b.heic", U2, 3, 30, None, 1.0),
    ]
    assert store.replace_file_expectations(rows) == 3
    # Same relpath now claimed by another asset, plus a duplicate insert in one batch fails
    # atomically: the previous rows survive untouched.
    with pytest.raises(sqlite3.IntegrityError):
        store.replace_file_expectations(
            [
                FileExpectation("c.heic", U1, 4, 40, None, 2.0),
                FileExpectation("c.heic", U1, 4, 40, None, 2.0),
            ]
        )
    assert set(store.list_file_expectations()) == {"a.heic", "a.xmp", "b.heic"}
    store.replace_file_expectations([FileExpectation("b.heic", U1, 5, 50, None, 3.0)])
    exp = store.list_file_expectations()
    assert set(exp) == {"b.heic"}
    assert exp["b.heic"].uuid == U1


def _create_v010_db(state: Path) -> None:
    state.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(state / "sync_state.db")
    conn.executescript(
        """
        CREATE TABLE synced_assets (
            uuid TEXT PRIMARY KEY, apple_mod_ts REAL NOT NULL, metadata_sig TEXT NOT NULL,
            exported_relpaths_json TEXT NOT NULL, synced_at REAL NOT NULL
        );
        CREATE TABLE problem_assets (
            uuid TEXT PRIMARY KEY, strikes INTEGER NOT NULL, first_failed_at REAL NOT NULL,
            next_retry_at REAL NOT NULL, quarantined INTEGER NOT NULL, last_error TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO synced_assets VALUES (?, ?, ?, ?, ?)", (U1, 1.5, "sig", '["a.heic"]', 2.5)
    )
    conn.execute("INSERT INTO problem_assets VALUES (?, ?, ?, ?, ?, ?)", (U2, 2, 1.0, 9.0, 0, "e"))
    conn.commit()
    conn.close()


def _dump(db: Path, table: str) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(db)
    try:
        return list(conn.execute(f"SELECT * FROM {table} ORDER BY uuid"))
    finally:
        conn.close()


def test_v010_db_upgrade_and_read_only_expectations(tmp_path: Path) -> None:
    state = tmp_path.resolve() / "state"
    _create_v010_db(state)
    db = state / "sync_state.db"
    synced_before = _dump(db, "synced_assets")
    problems_before = _dump(db, "problem_assets")

    # Read-only against the old schema: empty mapping, no error, no table created.
    assert SyncStateStore(state, read_only=True).list_file_expectations() == {}
    assert SyncStateStore(tmp_path / "absent", read_only=True).list_file_expectations() == {}

    store = SyncStateStore(state)
    conn = sqlite3.connect(db)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    finally:
        conn.close()
    assert {"file_expectations", "idx_file_expectations_uuid"} <= tables
    assert _dump(db, "synced_assets") == synced_before
    assert _dump(db, "problem_assets") == problems_before
    assert store.list_file_expectations() == {}


def test_dedup_uuids_survive_skip_list_rewrites(tmp_path: Path) -> None:
    state = tmp_path.resolve() / "state"
    assert SyncStateStore(state).add_dedup_uuids([U1], now_ts=5.0) == 1

    store = SyncStateStore(state)
    skip_file = state / SKIP_UUIDS_FILE
    for _ in range(2):
        assert store.write_skip_and_problem_files(extra_dedup_uuids=None) == (1, 0)
        assert skip_file.read_text(encoding="utf-8") == f"{U1}\n"
    # UUIDs from the caller are added to the stored ones, not saved.
    assert store.compute_skip_uuids(extra_dedup_uuids={U2}) == [U1, U2]
    assert store.compute_skip_uuids() == [U1]
    assert _dump(store.db_path, "dedup_uuids") == [(U1, 5.0)]


def test_run_transfer_keeps_dedup_uuids_in_the_skip_list(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    store.add_dedup_uuids([U2])
    files = _spool_asset(cfg, {"2026/a_11111111.heic": b"a"})
    _create_export_db(cfg.state_dir / "export.db", [(U1, str(p), "{}") for p in files.values()])
    assert _run(cfg, store).synced_uuids_updated == 1
    skipped = (cfg.state_dir / SKIP_UUIDS_FILE).read_text(encoding="utf-8").splitlines()
    assert U2 in skipped


def test_dedup_uuids_do_not_count_towards_the_safety_floor(tmp_path: Path) -> None:
    store = SyncStateStore(tmp_path.resolve() / "state")
    store.add_dedup_uuids([U1, U2])
    with pytest.raises(SkipListAbortError):
        store.compute_skip_uuids(min_floor=1)


def test_add_dedup_uuids_normalizes_ignores_invalid_and_is_idempotent(tmp_path: Path) -> None:
    store = SyncStateStore(tmp_path.resolve() / "state")
    assert store.add_dedup_uuids([]) == 0
    assert store.add_dedup_uuids(["", "not-a-uuid", f"{U1}/L0/001"]) == 0
    assert store.dedup_count() == 0

    lower = LIB_UUID.lower()
    assert store.add_dedup_uuids([f"  {lower}\n", LIB_UUID, "bad", U1], now_ts=1.0) == 2
    assert store.add_dedup_uuids(iter([lower, U1]), now_ts=9.0) == 0
    assert store.add_dedup_uuids([U1, U2], now_ts=9.0) == 1
    assert store.list_dedup_uuids() == {U1, U2, LIB_UUID}
    assert store.dedup_count() == 3
    # A repeated import keeps the first time.
    assert _dump(store.db_path, "dedup_uuids") == [(U1, 1.0), (U2, 9.0), (LIB_UUID, 1.0)]
    assert set(store.summary()) == {"synced_count", "problem_count", "quarantined_count"}


def test_dedup_uuids_on_read_only_and_upgraded_databases(tmp_path: Path) -> None:
    state = tmp_path.resolve() / "state"
    _create_v010_db(state)
    for old in (
        SyncStateStore(state, read_only=True),
        SyncStateStore(tmp_path / "absent", read_only=True),
    ):
        assert old.list_dedup_uuids() == set()
        assert old.dedup_count() == 0
        assert old.compute_skip_uuids() == []

    store = SyncStateStore(state)
    assert store.dedup_count() == 0
    store.add_dedup_uuids([U2])
    reader = SyncStateStore(state, read_only=True)
    assert reader.list_dedup_uuids() == {U2}
    assert reader.dedup_count() == 1


def test_read_only_corrupt_expectations_schema_still_surfaces(tmp_path: Path) -> None:
    state = tmp_path.resolve() / "state"
    state.mkdir()
    conn = sqlite3.connect(state / "sync_state.db")
    conn.execute("CREATE TABLE file_expectations (relpath TEXT)")
    conn.commit()
    conn.close()
    with pytest.raises(sqlite3.OperationalError):
        SyncStateStore(state, read_only=True).list_file_expectations()


def test_dry_run_writes_no_expectations(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    files = _spool_asset(cfg, {"2026/a_11111111.heic": b"a", "2026/a_11111111.xmp": b"x"})
    _create_export_db(cfg.state_dir / "export.db", [(U1, str(p), "{}") for p in files.values()])
    res = _run(cfg, store, dry_run=True)
    assert res.status == "dry_run"
    assert store.list_file_expectations() == {}
    assert all(p.exists() for p in files.values())


def test_build_file_expectations_nulls_hash_when_stamp_mismatches(tmp_path: Path) -> None:
    spool = tmp_path.resolve() / "spool"
    files = {
        "d/x_11111111.xmp": b"one",
        "d/y_11111111.xmp": b"two",
        "z_11111111.xmp": b"three",
    }
    for rel, data in files.items():
        (spool / rel).parent.mkdir(parents=True, exist_ok=True)
        (spool / rel).write_bytes(data)
    manifest = capture_spool_manifest(spool)
    (spool / "d" / "y_11111111.xmp").write_bytes(b"two-but-longer")
    (spool / "z_11111111.xmp").unlink()
    record = SyncedAssetRecord(U1, 1.0, "s", tuple(sorted(files)), 1.0)
    # Unsafe relpaths in a record are skipped instead of hashed.
    bad = SyncedAssetRecord(U2, 1.0, "s", ("../escape.xmp",), 1.0)
    out = {
        e.relpath: e
        for e in build_file_expectations(
            spool,
            [record, bad],
            {**manifest, "../escape.xmp": manifest["d/x_11111111.xmp"]},
            now_ts=7.0,
        )
    }
    assert set(out) == {*files, "../escape.xmp"}
    assert out["d/x_11111111.xmp"].xmp_sha256 == hashlib.sha256(b"one").hexdigest()
    assert out["d/y_11111111.xmp"].xmp_sha256 is None
    assert out["z_11111111.xmp"].xmp_sha256 is None
    assert out["../escape.xmp"].xmp_sha256 is None
    assert out["d/y_11111111.xmp"].st_size == 3  # baseline comes from the pre-rsync manifest
    assert {e.recorded_at for e in out.values()} == {7.0}


def test_build_file_expectations_nulls_hash_when_file_changes_while_hashing(
    tmp_path: Path,
) -> None:
    spool = tmp_path.resolve() / "spool"
    spool.mkdir()
    sidecar = spool / "a_11111111.xmp"
    sidecar.write_bytes(b"orig")
    manifest = capture_spool_manifest(spool)
    real_sha256 = hashlib.sha256
    mutated: list[bool] = []

    class _MutatingDigest:
        def __init__(self) -> None:
            self._inner = real_sha256()

        def update(self, chunk: bytes) -> None:
            if not mutated:
                mutated.append(True)
                with sidecar.open("ab") as fh:
                    fh.write(b"-appended")
            self._inner.update(chunk)

        def hexdigest(self) -> str:
            return self._inner.hexdigest()

    record = SyncedAssetRecord(U1, 1.0, "s", ("a_11111111.xmp",), 1.0)
    with patch("cloudalbumsync.transfer.hashlib.sha256", _MutatingDigest):
        out = build_file_expectations(spool, [record], manifest)
    assert [e.xmp_sha256 for e in out] == [None]


def test_build_file_expectations_deduplicates_relpath_upstream(tmp_path: Path) -> None:
    spool = tmp_path.resolve() / "spool"
    spool.mkdir()
    media = spool / "shared_11111111.heic"
    media.write_bytes(b"img")
    manifest = capture_spool_manifest(spool)
    first = SyncedAssetRecord(U1, 1.0, "s1", ("shared_11111111.heic",), 1.0)
    second = SyncedAssetRecord(U2, 2.0, "s2", ("shared_11111111.heic",), 2.0)
    out = build_file_expectations(spool, [first, second], manifest, now_ts=9.0)
    assert len(out) == 1
    assert out[0].relpath == "shared_11111111.heic"
    assert out[0].uuid == U2


# --- nested library folders ---------------------------------------------------------------

OTHER_UUID = "99999999-8888-4777-8666-555555555555"
TRUSTED = "cloudalbumsync.transfer.resolve_trusted_binary"


def _proc(rc: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=out, stderr=err)


class FakeNas:
    """Small remote tree answering the `test`, `cat`, `find`, `tee`, and rsync calls of a run.

    `markers` maps a folder to the text of its `.cas-library.json`. `overrides` maps a remote
    program, or a `cat` target folder, to a canned result or exception.
    """

    def __init__(
        self,
        markers: dict[str, str] | None = None,
        *,
        case_insensitive: bool = False,
        overrides: dict[str, subprocess.CompletedProcess[str] | Exception] | None = None,
    ) -> None:
        self.case_insensitive = case_insensitive
        self.markers = {self._key(d): text for d, text in (markers or {}).items()}
        self.overrides = overrides or {}
        self.commands: list[list[str]] = []

    def _key(self, folder: str) -> str:
        return folder.casefold() if self.case_insensitive else folder

    @property
    def programs(self) -> list[str]:
        return [cmd[0] for cmd in self.commands]

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        argv = ["rsync"] if cmd[0].endswith("rsync") else shlex.split(cmd[-1])
        self.commands.append(argv)
        folder = str(PurePosixPath(argv[-1]).parent)
        canned = self.overrides.get(argv[0]) or (
            self.overrides.get(folder) if argv[0] == "cat" else None
        )
        if isinstance(canned, Exception):
            raise canned
        if canned is not None:
            return canned
        if argv[0] == "cat":
            text = self.markers.get(self._key(folder))
            return (
                _proc(1, err="cat: No such file or directory") if text is None else _proc(0, text)
            )
        if argv[0] == "find":
            return _proc(0, self._find(argv))
        if argv[0] == "tee":
            self.markers[self._key(folder)] = kwargs["input"]
        return _proc()

    def _find(self, argv: list[str]) -> str:
        assert argv[-6:] == ["-mindepth", "2", "-maxdepth", "2", "-name", MARKER_FILENAME]
        root = argv[-7]
        hits = [d for d in self.markers if str(PurePosixPath(d).parent) == self._key(root)]
        return "".join(f"{root}/{PurePosixPath(d).name}/{MARKER_FILENAME}\n" for d in hits)


def _run_on(
    nas: FakeNas, root: Path, *, remote_path: str = OWN_DIR, dry_run: bool = False
) -> TransferRunResult:
    """Run a transfer with one unaccounted photo in the spool, so only rsync can copy it."""
    cfg = _cfg(root.resolve())
    cfg = replace(cfg, nas=replace(cfg.nas, remote_path=remote_path))
    (cfg.spool.dir / "a.heic").write_bytes(b"photo")
    _create_export_db(cfg.state_dir / "export.db", [(U1, "not-in-spool.heic", "{}")])
    with patch(TRUSTED, side_effect=lambda n: f"/usr/bin/{n}"):
        return run_transfer(
            cfg,
            SyncStateStore(cfg.state_dir),
            library_uuid=LIB_UUID,
            dry_run=dry_run,
            runner=nas,
            sleeper=lambda _: None,
        )


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    ("remote_path", "other_dir", "case_insensitive", "conflict_dir"),
    [
        pytest.param("/volume1/photos/b", "/volume1/photos", False, "/volume1/photos", id="parent"),
        pytest.param("/volume1/a/b/c", "/volume1", False, "/volume1", id="three-levels-up"),
        pytest.param("/volume1/photos", "/volume1/photos/b", False, "/volume1/photos/b", id="sub"),
        pytest.param(
            "/volume1/photos/b/", "/volume1/photos", False, "/volume1/photos", id="slash-parent"
        ),
        pytest.param(
            "/volume1/photos/", "/volume1/photos/b", False, "/volume1/photos/b", id="slash-sub"
        ),
        pytest.param("/volume1/photos/a", "/volume1/photos/b", False, None, id="siblings"),
        pytest.param("/volume1/photos", "/volume1/photos-b", False, None, id="shared-prefix"),
        pytest.param(
            "/volume1/Photos/b", "/volume1/photos", True, "/volume1/Photos", id="nocase-parent"
        ),
        pytest.param(
            "/volume1/Photos", "/volume1/photos/b", True, "/volume1/Photos/b", id="nocase-sub"
        ),
        pytest.param("/volume1/Photos/b", "/volume1/photos", False, None, id="case-sensitive"),
    ],
)
def test_nested_library_folders_are_refused(
    tmp_path: Path,
    remote_path: str,
    other_dir: str,
    case_insensitive: bool,
    conflict_dir: str | None,
    dry_run: bool,
) -> None:
    nas = FakeNas({other_dir: _marker(OTHER_UUID)}, case_insensitive=case_insensitive)
    before = dict(nas.markers)
    if conflict_dir is None:
        res = _run_on(nas, tmp_path, remote_path=remote_path, dry_run=dry_run)
        assert res.status == ("dry_run" if dry_run else "ok")
        assert res.warnings == ()
        assert ("rsync" in nas.programs) is not dry_run
    else:
        with pytest.raises(RemoteLibraryMismatchError) as err:
            _run_on(nas, tmp_path, remote_path=remote_path, dry_run=dry_run)
        assert f"'{conflict_dir}'" in str(err.value)
        assert "<remote_root>/<name>" in str(err.value)
        assert "rsync" not in nas.programs
    if dry_run or conflict_dir is not None:
        assert set(nas.programs) <= {"test", "cat", "find", "readlink"}
        assert nas.markers == before


def test_nested_check_also_stops_an_already_initialized_library(tmp_path: Path) -> None:
    nas = FakeNas({OWN_DIR: _marker(LIB_UUID), "/volume1/photos": _marker(OTHER_UUID)})
    with pytest.raises(RemoteLibraryMismatchError, match="'/volume1/photos'"):
        _run_on(nas, tmp_path)
    assert "rsync" not in nas.programs


def test_same_library_markers_in_parent_and_subfolder_are_allowed(tmp_path: Path) -> None:
    same = _marker(LIB_UUID)
    nas = FakeNas({"/volume1": same, f"{OWN_DIR}/old": same})
    assert _run_on(nas, tmp_path).status == "ok"
    # `/` is never inspected, and the listing is a single command.
    assert ["cat", f"/{MARKER_FILENAME}"] not in nas.commands
    assert nas.programs.count("find") == 1


@pytest.mark.parametrize("folder", ["/volume1", f"{OWN_DIR}/b"])
@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (_proc(0, "{bad"), "corrupt"),
        (_proc(0, "{}"), "does not identify a library"),
        (_proc(0, ""), "corrupt"),
        (_proc(1, err="cat: Permission denied"), "cannot be read"),
    ],
)
def test_untrustworthy_nested_marker_is_refused(
    tmp_path: Path, folder: str, answer: subprocess.CompletedProcess[str], reason: str
) -> None:
    nas = FakeNas({folder: "present"}, overrides={folder: answer})
    with pytest.raises(RemoteLibraryMismatchError, match=reason) as err:
        _run_on(nas, tmp_path)
    assert f"'{folder}'" in str(err.value)
    assert not {"rsync", "tee"} & set(nas.programs)


@pytest.mark.parametrize("folder", ["/volume1", f"{OWN_DIR}/b"])
@pytest.mark.parametrize(
    "answer", [_proc(255, err="Connection reset"), subprocess.TimeoutExpired("ssh", 20)]
)
def test_lost_connection_while_reading_nested_marker_is_a_transfer_error(
    tmp_path: Path, folder: str, answer: subprocess.CompletedProcess[str] | Exception
) -> None:
    nas = FakeNas({folder: _marker(LIB_UUID)}, overrides={folder: answer})
    with pytest.raises(TransferError, match="connection") as err:
        _run_on(nas, tmp_path)
    assert not isinstance(err.value, RemoteLibraryMismatchError)
    assert not {"rsync", "tee"} & set(nas.programs)


LISTED = f"{OWN_DIR}/b/{MARKER_FILENAME}\n"


@pytest.mark.parametrize(
    "listing",
    [
        _proc(1, err="find: Permission denied"),
        _proc(255, err="Connection reset"),
        subprocess.TimeoutExpired("ssh", 20),
        subprocess.TimeoutExpired("ssh", 20, output=LISTED.encode()),
        _proc(1, out=LISTED),
    ],
)
@pytest.mark.parametrize("dry_run", [False, True])
def test_incomplete_subfolder_listing_is_only_a_warning(
    tmp_path: Path, listing: subprocess.CompletedProcess[str] | Exception, dry_run: bool
) -> None:
    nas = FakeNas({f"{OWN_DIR}/b": _marker(LIB_UUID)}, overrides={"find": listing})
    res = _run_on(nas, tmp_path, dry_run=dry_run)
    assert res.status == ("dry_run" if dry_run else "ok")
    assert len(res.warnings) == 1
    assert "subfolders" in res.warnings[0]
    assert res.to_dict()["warnings"]


def test_empty_spool_result_keeps_the_listing_warning(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    nas = FakeNas(overrides={"find": _proc(1)})
    with patch(TRUSTED, side_effect=lambda n: f"/usr/bin/{n}"):
        res = run_transfer(cfg, SyncStateStore(cfg.state_dir), library_uuid=LIB_UUID, runner=nas)
    assert res.status == "empty_spool"
    assert len(res.warnings) == 1


@pytest.mark.parametrize(
    "listing",
    [
        _proc(1, out=LISTED),
        subprocess.TimeoutExpired("ssh", 20, output=LISTED.encode()),
        subprocess.TimeoutExpired("ssh", 20, output=LISTED),
    ],
)
def test_conflict_shown_by_an_incomplete_listing_is_refused(
    tmp_path: Path, listing: subprocess.CompletedProcess[str] | Exception
) -> None:
    nas = FakeNas({f"{OWN_DIR}/b": _marker(OTHER_UUID)}, overrides={"find": listing})
    with pytest.raises(RemoteLibraryMismatchError, match=f"'{OWN_DIR}/b'"):
        _run_on(nas, tmp_path)


@pytest.mark.parametrize("folder", [f"{OWN_DIR}/b c", f"{OWN_DIR}/\x1b[31mb", "/etc/b"])
def test_listed_marker_with_unsafe_path_is_refused_without_reading_it(
    tmp_path: Path, folder: str
) -> None:
    nas = FakeNas(overrides={"find": _proc(0, f"login banner\n{folder}/{MARKER_FILENAME}\n")})
    with pytest.raises(RemoteLibraryMismatchError) as err:
        _run_on(nas, tmp_path)
    assert repr(folder) in str(err.value)
    assert "\x1b" not in str(err.value)
    assert ["cat", f"{folder}/{MARKER_FILENAME}"] not in nas.commands


def test_symlinked_destination_checks_physical_ancestors(tmp_path: Path) -> None:
    nas = FakeNas(
        {"/volume1/library-a": _marker(OTHER_UUID)},
        overrides={"readlink": _proc(0, "/volume1/library-a/inner\n")},
    )
    with pytest.raises(RemoteLibraryMismatchError, match="'/volume1/library-a'"):
        _run_on(nas, tmp_path, remote_path="/volume1/alias")
    assert "rsync" not in nas.programs


def test_crlf_listing_still_finds_subfolder_markers(tmp_path: Path) -> None:
    nas = FakeNas(
        {f"{OWN_DIR}/b": _marker(OTHER_UUID)},
        overrides={"find": _proc(0, f"{OWN_DIR}/b/{MARKER_FILENAME}\r\n")},
    )
    with pytest.raises(RemoteLibraryMismatchError, match=f"'{OWN_DIR}/b'"):
        _run_on(nas, tmp_path)


def test_subfolder_find_uses_dash_L_bounded_to_depth_2(tmp_path: Path) -> None:
    nas = FakeNas({OWN_DIR: _marker(LIB_UUID)})
    _run_on(nas, tmp_path, dry_run=True)
    find_cmd = next(cmd for cmd in nas.commands if cmd[0] == "find")
    assert find_cmd == [
        "find",
        "-L",
        OWN_DIR,
        "-mindepth",
        "2",
        "-maxdepth",
        "2",
        "-name",
        MARKER_FILENAME,
    ]


@pytest.mark.parametrize(
    ("override", "match"),
    [
        (subprocess.TimeoutExpired(["ssh"], 20), "timed out while resolving NAS path"),
        (_proc(255, err="ssh: connection lost"), "exit=255"),
        (_proc(1, err="readlink: Permission denied"), "exit=1"),
        (_proc(0, "/volume1/\x1b[31mbad\n"), "unsafe"),
    ],
)
def test_readlink_failure_fails_closed_without_rsync(
    tmp_path: Path, override: subprocess.CompletedProcess[str] | Exception, match: str
) -> None:
    nas = FakeNas({OWN_DIR: _marker(LIB_UUID)}, overrides={"readlink": override})
    with pytest.raises(TransferError, match=match):
        _run_on(nas, tmp_path)
    assert "rsync" not in nas.programs


@pytest.mark.parametrize(
    "override",
    [
        _proc(127, err="sh: readlink: not found"),
        _proc(1, err="readlink: illegal option -- f"),
        _proc(1, err="readlink: invalid option -- 'f'"),
    ],
)
def test_unsupported_readlink_falls_back_to_logical_ancestors(
    tmp_path: Path, override: subprocess.CompletedProcess[str]
) -> None:
    nas = FakeNas(
        {"/volume1/photos": _marker(OTHER_UUID)},
        overrides={"readlink": override},
    )
    with pytest.raises(RemoteLibraryMismatchError, match="'/volume1/photos'"):
        _run_on(nas, tmp_path)
    assert "rsync" not in nas.programs


# --- person names in the database backup (issue #195) --------------------------------------------

PERSON = "Zebulina Quackenworth"
# Tables, indexes and triggers of osxphotos 0.78.3 (export database 11.1) that matter here.
OSXPHOTOS_SCHEMA = """
CREATE TABLE version (id INTEGER PRIMARY KEY, osxphotos TEXT, exportdb TEXT);
CREATE TABLE export_data (
    id INTEGER PRIMARY KEY, filepath_normalized TEXT NOT NULL, filepath TEXT NOT NULL,
    uuid TEXT NOT NULL, digest TEXT, export_options INTEGER, timestamp DATETIME, error JSON,
    UNIQUE(filepath_normalized)
);
CREATE INDEX idx_export_data_uuid ON export_data (uuid);
CREATE TABLE export_results_data (id INTEGER PRIMARY KEY, datetime TEXT, export_results BLOB);
CREATE TABLE config (id INTEGER PRIMARY KEY, datetime TEXT, config TEXT);
CREATE TABLE photoinfo (
    id INTEGER PRIMARY KEY, uuid TEXT NOT NULL, photoinfo JSON, UNIQUE(uuid)
);
CREATE UNIQUE INDEX idx_photoinfo_uuid ON photoinfo (uuid);
CREATE TABLE history_path (
    id INTEGER PRIMARY KEY, filepath_normalized TEXT NOT NULL, uuid TEXT NOT NULL
);
CREATE TABLE history (
    id INTEGER PRIMARY KEY, filepath_id INTEGER, datetime DATETIME, action TEXT, diff JSON
);
CREATE INDEX idx_history_filepath_id ON history (filepath_id);
CREATE TRIGGER insert_history_datetime_trigger AFTER INSERT ON history
BEGIN
    UPDATE history SET datetime = STRFTIME('%Y-%m-%d %H:%M:%f', 'NOW') WHERE id = NEW.id;
END;
"""
NAME_TABLES = {"photoinfo", "history"}
BLOCK_DELETE = "CREATE TRIGGER block BEFORE DELETE ON {} BEGIN SELECT RAISE(ABORT, 'no'); END"


def _create_osxphotos_db(db_path: Path) -> None:
    """Write an `export.db` in WAL mode, as osxphotos does, with `PERSON` in both name tables.

    One name is in a deleted row, so it is only in the unused space of the file.
    """
    info = json.dumps({"persons": [PERSON], "face_info": [{"name": PERSON}], "pad": "x" * 6000})
    diff = json.dumps([["change", "persons", [PERSON, "_UNKNOWN_"]]])
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(OSXPHOTOS_SCHEMA)
    conn.execute("INSERT INTO version (osxphotos, exportdb) VALUES ('0.78.3', '11.1')")
    conn.execute("INSERT INTO config (datetime, config) VALUES ('2026-12-01', 'update = true')")
    conn.execute("INSERT INTO export_results_data (export_results) VALUES (x'00ff10')")
    for i in range(20):
        path, uuid = f"2026/img_{i}.heic", f"{i:08d}-1111-4111-8111-111111111111"
        conn.execute(
            "INSERT INTO export_data (filepath_normalized, filepath, uuid, digest)"
            " VALUES (?, ?, ?, ?)",
            (path, path.upper(), uuid, f"digest-{i}"),
        )
        conn.execute("INSERT INTO photoinfo (uuid, photoinfo) VALUES (?, ?)", (uuid, info))
        conn.execute(
            "INSERT INTO history_path (filepath_normalized, uuid) VALUES (?, ?)", (path, uuid)
        )
        conn.execute(
            "INSERT INTO history (filepath_id, action, diff) VALUES (?, 'update', ?)", (i + 1, diff)
        )
    conn.commit()
    conn.execute("DELETE FROM photoinfo WHERE id = 20")
    conn.commit()
    conn.close()


def _execute(db_path: Path, sql: str) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(sql)
    conn.commit()
    conn.close()


def _db_content(db_path: Path) -> tuple[list[Any], dict[str, list[Any]]]:
    """Return the schema and the rows of every table."""
    conn = sqlite3.connect(db_path)
    schema = conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall()
    tables = {
        name: conn.execute(f"SELECT * FROM {name} ORDER BY id").fetchall()
        for kind, name, _sql in schema
        if kind == "table"
    }
    conn.close()
    return schema, tables


class BackupNas(FakeNas):
    """`FakeNas` that keeps the database file sent by the backup."""

    def __init__(self, received: Path) -> None:
        super().__init__({OWN_DIR: _marker(LIB_UUID)})
        self.received = received

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--whole-file" in cmd and cmd[-1].endswith("/export.db"):
            source = Path(cmd[-2])
            assert [p.name for p in source.parent.iterdir()] == ["export.db"]
            self.received.write_bytes(source.read_bytes())
        return super().__call__(cmd, **kwargs)


def _names_cfg(root: Path, *, xmp_person_names: bool) -> AppConfig:
    cfg = _cfg(root.resolve())
    return replace(cfg, spool=replace(cfg.spool, xmp_person_names=xmp_person_names))


def _backup(cfg: AppConfig, nas: FakeNas) -> str:
    with patch(TRUSTED, side_effect=lambda n: f"/usr/bin/{n}"):
        return maybe_backup_export_db(cfg, LIB_UUID, runner=nas, sleeper=lambda _: None)


def test_backup_without_person_names_removes_only_details_and_history(tmp_path: Path) -> None:
    cfg = _names_cfg(tmp_path, xmp_person_names=False)
    export_db = cfg.state_dir / "export.db"
    _create_osxphotos_db(export_db)
    original = export_db.read_bytes()
    assert PERSON.encode() in original
    nas = BackupNas(tmp_path / "received.db")

    assert _backup(cfg, nas) == "ok"

    assert PERSON.encode() not in nas.received.read_bytes()
    assert export_db.read_bytes() == original
    schema, tables = _db_content(export_db)
    sent_schema, sent_tables = _db_content(nas.received)
    assert sent_schema == schema
    assert all(tables.values())
    assert sent_tables == {n: [] if n in NAME_TABLES else rows for n, rows in tables.items()}


def test_backup_with_person_names_sends_the_whole_database(tmp_path: Path) -> None:
    cfg = _names_cfg(tmp_path, xmp_person_names=True)
    export_db = cfg.state_dir / "export.db"
    _create_osxphotos_db(export_db)
    nas = BackupNas(tmp_path / "received.db")

    assert _backup(cfg, nas) == "ok"

    assert nas.received.stat().st_size == export_db.stat().st_size
    assert _db_content(nas.received) == _db_content(export_db)


@pytest.mark.parametrize("missing", [("history",), ("photoinfo",), ("history", "photoinfo")])
def test_backup_without_person_names_accepts_missing_tables(
    tmp_path: Path, missing: tuple[str, ...]
) -> None:
    cfg = _names_cfg(tmp_path, xmp_person_names=False)
    export_db = cfg.state_dir / "export.db"
    _create_osxphotos_db(export_db)
    for table in missing:
        _execute(export_db, f"DROP TABLE {table}")
    nas = BackupNas(tmp_path / "received.db")

    assert _backup(cfg, nas) == "ok"
    assert PERSON.encode() not in nas.received.read_bytes()


@pytest.mark.parametrize("table", sorted(NAME_TABLES))
def test_failed_name_removal_sends_nothing_and_is_retried(tmp_path: Path, table: str) -> None:
    cfg = _names_cfg(tmp_path, xmp_person_names=False)
    export_db = cfg.state_dir / "export.db"
    _create_osxphotos_db(export_db)
    _execute(export_db, BLOCK_DELETE.format(table))
    (cfg.spool.dir / "a.heic").write_bytes(b"photo")
    store = SyncStateStore(cfg.state_dir)
    nas = BackupNas(tmp_path / "received.db")

    res = _run(cfg, store, runner=nas)

    assert (res.status, res.db_backup_status) == ("ok", "failed_name_removal")
    assert not nas.received.exists()
    assert not any(".cas-dr" in arg for argv in nas.commands for arg in argv)
    assert not (cfg.state_dir / LAST_BACKUP_STAMP).exists()
    assert not list(cfg.state_dir.glob("cas-db-bak-*"))

    _execute(export_db, "DROP TRIGGER block")
    assert _run(cfg, store, runner=nas).db_backup_status == "ok"
    assert PERSON.encode() not in nas.received.read_bytes()
