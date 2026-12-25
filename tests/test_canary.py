from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from cloudalbumsync.canary import (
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
