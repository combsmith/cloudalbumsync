from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from cloudalbumsync.canary import (
    REQUIRED_PHOTOS_TABLES,
    _open_wal_copy,
    check_osxphotos_cli,
    check_photos_automation_tcc,
    open_photos_sqlite_readonly,
    verify_photos_library_schema,
    verify_system_photo_library,
)
from cloudalbumsync.exceptions import (
    CanaryFailedError,
    SystemLibraryMismatchError,
    TCCPermissionError,
)
from tests.macos27_photos_db import CORE_DATA_FTS_TABLE, add_core_data_fts_table, damage_table


def _make_photos_db(
    lib_path: Path, *, library_uuid: str = "11111111-2222-3333-4444-555555555555"
) -> Path:
    db_dir = lib_path / "database"
    db_dir.mkdir(parents=True)
    db_file = db_dir / "Photos.sqlite"
    conn = sqlite3.connect(db_file)
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.executescript(
        """
        CREATE TABLE ZASSET (Z_PK INTEGER PRIMARY KEY, ZUUID TEXT);
        CREATE TABLE ZADDITIONALASSETATTRIBUTES (Z_PK INTEGER PRIMARY KEY);
        CREATE TABLE Z_METADATA (Z_UUID TEXT);
        """
    )
    conn.execute("INSERT INTO Z_METADATA (Z_UUID) VALUES (?)", (library_uuid,))
    conn.execute("INSERT INTO ZASSET (ZUUID) VALUES (?)", ("AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE",))
    conn.commit()
    conn.close()
    return db_file


def test_verify_photos_library_schema(tmp_path: Path) -> None:
    lib = tmp_path.resolve() / "Photos Library.photoslibrary"
    _make_photos_db(lib)
    info = verify_photos_library_schema(lib)
    assert info["library_uuid"] == "11111111-2222-3333-4444-555555555555"
    assert info["asset_count"] == 1


def test_wal_copy_fallback_when_direct_ro_fails(tmp_path: Path) -> None:
    lib = tmp_path.resolve() / "Photos Library.photoslibrary"
    db_file = _make_photos_db(lib)
    # Keep a live writer connection open so a second uncheckpointed row lives in -wal only.
    writer = sqlite3.connect(db_file)
    writer.execute("PRAGMA wal_autocheckpoint = 0;")
    writer.execute(
        "INSERT INTO ZASSET (ZUUID) VALUES (?)", ("11111111-1111-4111-8111-111111111111",)
    )
    writer.commit()
    try:
        real_connect = sqlite3.connect
        calls = {"n": 0}

        def flaky_connect(
            database: str | Path, timeout: float = 5.0, uri: bool = False
        ) -> sqlite3.Connection:
            calls["n"] += 1
            if calls["n"] == 1:
                raise sqlite3.OperationalError("unable to open database file")
            return real_connect(database, timeout=timeout, uri=uri)

        with (
            patch("cloudalbumsync.canary.sqlite3.connect", side_effect=flaky_connect),
            open_photos_sqlite_readonly(lib, scratch_root=tmp_path.resolve()) as conn,
        ):
            assert conn.execute("SELECT COUNT(*) FROM ZASSET").fetchone()[0] == 2
        assert calls["n"] == 2
    finally:
        writer.close()


def test_wal_copy_rejects_concurrent_mutation(tmp_path: Path) -> None:
    lib = tmp_path.resolve() / "Photos Library.photoslibrary"
    db_file = _make_photos_db(lib)
    seq = iter([(1, 1, 1), (1, 1, 1), (1, 2, 2), (1, 1, 1)] * 3)
    with (
        patch("cloudalbumsync.canary._stat_sig", side_effect=lambda _p: next(seq)),
        patch("cloudalbumsync.canary.time.sleep"),
        pytest.raises(CanaryFailedError, match="changed concurrently"),
        _open_wal_copy(db_file, scratch_root=tmp_path.resolve()),
    ):
        pass


def test_wal_copy_opens_library_with_unknown_fts_tokenizer(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    db_file = _make_photos_db(root / "Photos Library.photoslibrary")
    add_core_data_fts_table(db_file)
    with _open_wal_copy(db_file, scratch_root=root) as conn:
        assert conn.execute("SELECT COUNT(*) FROM ZASSET").fetchone()[0] == 1
        assert conn.execute("SELECT Z_UUID FROM Z_METADATA").fetchone()[0].startswith("1111")
        with pytest.raises(
            sqlite3.OperationalError, match=r"no such tokenizer|vtable constructor failed"
        ):
            conn.execute(f"SELECT * FROM {CORE_DATA_FTS_TABLE}")


@pytest.mark.parametrize("table", sorted(REQUIRED_PHOTOS_TABLES))
def test_wal_copy_detects_required_table_damage_despite_unknown_tokenizer(
    tmp_path: Path, table: str
) -> None:
    root = tmp_path.resolve()
    db_file = _make_photos_db(root / "Photos Library.photoslibrary")
    add_core_data_fts_table(db_file)
    damage_table(db_file, table)
    with (
        patch("cloudalbumsync.canary.time.sleep"),
        pytest.raises(CanaryFailedError, match="integrity check failed") as excinfo,
        _open_wal_copy(db_file, scratch_root=root),
    ):
        pass
    assert table in str(excinfo.value)
    assert "changed concurrently" not in str(excinfo.value)


def test_wal_copy_keeps_whole_database_check_without_unknown_tokenizer(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    db_file = _make_photos_db(root / "Photos Library.photoslibrary")
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE ZUNRELATED (Z_PK INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    damage_table(db_file, "ZUNRELATED")
    with (
        patch("cloudalbumsync.canary.time.sleep") as sleep,
        pytest.raises(CanaryFailedError, match="integrity check failed") as excinfo,
        _open_wal_copy(db_file, scratch_root=root),
    ):
        pass
    assert sleep.call_count == 2
    assert "changed concurrently" not in str(excinfo.value)


def test_unknown_tokenizer_library_missing_required_table_names_it(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    lib = root / "Photos Library.photoslibrary"
    db_file = _make_photos_db(lib)
    conn = sqlite3.connect(db_file)
    conn.execute("DROP TABLE ZADDITIONALASSETATTRIBUTES")
    conn.commit()
    conn.close()
    add_core_data_fts_table(db_file)
    real_connect = sqlite3.connect
    calls = {"n": 0}

    def flaky_connect(
        database: str | Path, timeout: float = 5.0, uri: bool = False
    ) -> sqlite3.Connection:
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("unable to open database file")
        return real_connect(database, timeout=timeout, uri=uri)

    with (
        patch("cloudalbumsync.canary.sqlite3.connect", side_effect=flaky_connect),
        pytest.raises(
            CanaryFailedError, match="missing required tables: ZADDITIONALASSETATTRIBUTES"
        ),
    ):
        verify_photos_library_schema(lib, scratch_root=root)


def test_unknown_tokenizer_library_missing_z_metadata_names_it(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    lib = root / "Photos Library.photoslibrary"
    db_file = _make_photos_db(lib)
    conn = sqlite3.connect(db_file)
    conn.execute("DROP TABLE Z_METADATA")
    conn.commit()
    conn.close()
    add_core_data_fts_table(db_file)
    real_connect = sqlite3.connect
    calls = {"n": 0}

    def flaky_connect(
        database: str | Path, timeout: float = 5.0, uri: bool = False
    ) -> sqlite3.Connection:
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("unable to open database file")
        return real_connect(database, timeout=timeout, uri=uri)

    with (
        patch("cloudalbumsync.canary.sqlite3.connect", side_effect=flaky_connect),
        pytest.raises(CanaryFailedError, match="missing required tables: Z_METADATA"),
    ):
        verify_photos_library_schema(lib, scratch_root=root)


def test_wal_copy_leaves_missing_z_metadata_to_schema_verification(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    db_file = _make_photos_db(root / "Photos Library.photoslibrary")
    conn = sqlite3.connect(db_file)
    conn.execute("DROP TABLE Z_METADATA")
    conn.commit()
    conn.close()
    with _open_wal_copy(db_file, scratch_root=root) as copy_conn:
        names = {r[0] for r in copy_conn.execute("SELECT name FROM sqlite_master")}
    assert "Z_METADATA" not in names


def test_wal_copy_succeeds_on_third_attempt_and_cleans_up(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    db_file = _make_photos_db(root / "Photos Library.photoslibrary")
    scratch = root / "scratch"
    scratch.mkdir()
    changed = [(1, 1, 1), None, (1, 2, 2), None]
    stable = [(1, 2, 2), None, (1, 2, 2), None]
    with (
        patch("cloudalbumsync.canary._stat_sig", side_effect=[*changed, *changed, *stable]),
        patch("cloudalbumsync.canary.time.sleep") as sleep,
        _open_wal_copy(db_file, scratch_root=scratch) as conn,
    ):
        (private_dir,) = scratch.iterdir()
        assert stat.S_IMODE(private_dir.stat().st_mode) == 0o700
        assert conn.execute("SELECT COUNT(*) FROM ZASSET").fetchone()[0] == 1
    assert sleep.call_count == 2
    assert list(scratch.iterdir()) == []


def test_wal_copy_cleans_up_scratch_after_failure(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    db_file = _make_photos_db(root / "Photos Library.photoslibrary")
    damage_table(db_file, "ZASSET")
    scratch = root / "scratch"
    scratch.mkdir()
    with (
        patch("cloudalbumsync.canary.time.sleep"),
        pytest.raises(CanaryFailedError),
        _open_wal_copy(db_file, scratch_root=scratch),
    ):
        pass
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("name", ["Photos.sqlite", "Photos.sqlite-wal", "Photos.sqlite-shm"])
def test_wal_copy_refuses_symlinked_source(tmp_path: Path, name: str) -> None:
    root = tmp_path.resolve()
    db_file = _make_photos_db(root / "Photos Library.photoslibrary")
    target = root / "elsewhere"
    shutil.copyfile(db_file, target)
    source = db_file.with_name(name)
    source.unlink(missing_ok=True)
    source.symlink_to(target)
    with (
        pytest.raises(CanaryFailedError, match="Refusing symlinked file"),
        _open_wal_copy(db_file, scratch_root=root),
    ):
        pass


def test_wal_copy_refuses_fifo_source(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    db_file = _make_photos_db(root / "Photos Library.photoslibrary")
    os.mkfifo(db_file.with_name("Photos.sqlite-wal"), 0o600)
    with (
        pytest.raises(CanaryFailedError, match="Refusing non-regular file"),
        _open_wal_copy(db_file, scratch_root=root),
    ):
        pass


@pytest.mark.parametrize("shm_mode", [0o600, 0o000])
def test_wal_copy_reads_wal_rows_despite_unusable_shm(tmp_path: Path, shm_mode: int) -> None:
    root = tmp_path.resolve()
    live_db = _make_photos_db(root / "Live.photoslibrary")
    writer = sqlite3.connect(live_db)
    try:
        writer.execute("PRAGMA wal_autocheckpoint = 0;")
        writer.execute("INSERT INTO ZASSET (ZUUID) VALUES ('wal-only')")
        writer.commit()
        copied = root / "Copied.photoslibrary" / "database"
        shutil.copytree(live_db.parent, copied)
    finally:
        writer.close()
    shm = copied / "Photos.sqlite-shm"
    shm.write_bytes(b"\xff" * 32768)
    shm.chmod(shm_mode)
    with _open_wal_copy(copied / "Photos.sqlite", scratch_root=root) as conn:
        assert conn.execute("SELECT COUNT(*) FROM ZASSET").fetchone()[0] == 2


def test_tcc_permission_error_message_mentions_reauthorize(tmp_path: Path) -> None:
    lib = tmp_path.resolve() / "Photos Library.photoslibrary"
    _make_photos_db(lib)
    with (
        patch("cloudalbumsync.canary.sqlite3.connect", side_effect=PermissionError("EPERM")),
        pytest.raises(TCCPermissionError, match="Full Disk Access") as excinfo,
    ):
        verify_photos_library_schema(lib)
    assert "cas doctor" in str(excinfo.value)


def test_verify_system_photo_library_mismatch(tmp_path: Path) -> None:
    a = tmp_path.resolve() / "A.photoslibrary"
    b = tmp_path.resolve() / "B.photoslibrary"
    a.mkdir()
    b.mkdir()
    verify_system_photo_library(a, system_library=a)
    with pytest.raises(SystemLibraryMismatchError):
        verify_system_photo_library(a, system_library=b)
    with (
        patch("cloudalbumsync.canary.sys.platform", "darwin"),
        patch("cloudalbumsync.canary.detect_system_photo_library", return_value=None),
        pytest.raises(SystemLibraryMismatchError, match="Could not determine"),
    ):
        verify_system_photo_library(a)


def test_check_automation_tcc_and_osxphotos_cli() -> None:
    denied = subprocess.CompletedProcess(
        args=[], returncode=1, stdout="", stderr="execution error: (-1743)"
    )
    with (
        patch("cloudalbumsync.canary.sys.platform", "darwin"),
        patch("cloudalbumsync.canary.resolve_trusted_binary", return_value="/usr/bin/osascript"),
        patch("cloudalbumsync.canary.subprocess.run", return_value=denied),
        pytest.raises(TCCPermissionError, match="-1743"),
    ):
        check_photos_automation_tcc()

    ok_proc = subprocess.CompletedProcess(
        args=[], returncode=0, stdout="osxphotos, version 0.70.1\n", stderr=""
    )
    with (
        patch(
            "cloudalbumsync.canary.resolve_trusted_binary",
            return_value="/opt/homebrew/bin/osxphotos",
        ),
        patch("cloudalbumsync.canary.subprocess.run", return_value=ok_proc),
    ):
        assert "0.70.1" in check_osxphotos_cli()

    old_proc = subprocess.CompletedProcess(
        args=[], returncode=0, stdout="osxphotos, version 0.60.0\n", stderr=""
    )
    with (
        patch(
            "cloudalbumsync.canary.resolve_trusted_binary",
            return_value="/opt/homebrew/bin/osxphotos",
        ),
        patch("cloudalbumsync.canary.subprocess.run", return_value=old_proc),
        pytest.raises(CanaryFailedError, match="older than"),
    ):
        check_osxphotos_cli()
