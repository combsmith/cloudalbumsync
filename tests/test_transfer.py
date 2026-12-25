from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cloudalbumsync.exceptions import RemoteLibraryMismatchError, SkipListAbortError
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


# --- file_expectations (issue #32) -------------------------------------------------------------

U2 = "22222222-2222-4222-8222-222222222222"


def _ok_runner() -> MagicMock:
    return MagicMock(
        return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
    )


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

    def mutate_during_rsync(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if cmd[0].endswith("rsync"):
            files["2026/a_11111111.heic.xmp"].write_bytes(b"edited-mid-transfer")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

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
