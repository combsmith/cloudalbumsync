"""Preflight canaries for Photos.sqlite WAL safety, TCC permissions, and osxphotos."""

from __future__ import annotations

import os
import plistlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ._safe_io import resolve_trusted_binary, sqlite_ro_uri
from .exceptions import (
    CanaryFailedError,
    SystemLibraryMismatchError,
    TCCPermissionError,
    UnsafePathError,
)

REQUIRED_PHOTOS_TABLES = frozenset({"ZASSET", "ZADDITIONALASSETATTRIBUTES", "Z_METADATA"})
MIN_OSXPHOTOS_VERSION = (0, 68, 0)
_VERSION_RE = re.compile(r"\b(\d{1,6})\.(\d{1,6})\.(\d{1,6})\b")


@contextmanager
def open_photos_sqlite_readonly(
    library_path: Path, *, scratch_root: Path | None = None
) -> Iterator[sqlite3.Connection]:
    """Open `Photos.sqlite` read-only, copying DB+WAL to private scratch if `-shm` fails.

    Avoids `immutable=1` on a live WAL database (which risks SQLITE_CORRUPT or missing
    recent transactions).
    """
    db_path = library_path / "database" / "Photos.sqlite"
    if not db_path.exists():
        raise CanaryFailedError(f"Photos.sqlite not found at {db_path}")

    try:
        conn = sqlite3.connect(sqlite_ro_uri(db_path), uri=True, timeout=10.0)
        conn.execute("PRAGMA query_only = ON;")
        conn.execute("SELECT 1 FROM Z_METADATA LIMIT 1;")
    except PermissionError as exc:
        raise TCCPermissionError(_tcc_fda_message(db_path)) from exc
    except sqlite3.OperationalError as exc:
        if (
            "unable to open database file" not in str(exc).lower()
            and "readonly" not in str(exc).lower()
        ):
            raise CanaryFailedError(f"Photos.sqlite canary query failed: {exc}") from exc
        with _open_wal_copy(db_path, scratch_root=scratch_root) as copy_conn:
            yield copy_conn
        return

    try:
        yield conn
    finally:
        conn.close()


def _stat_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (st.st_ino, st.st_size, st.st_mtime_ns)


@contextmanager
def _open_wal_copy(
    db_path: Path, *, scratch_root: Path | None = None
) -> Iterator[sqlite3.Connection]:
    base_dir = str(scratch_root) if scratch_root is not None else None
    tmp = Path(tempfile.mkdtemp(prefix="cas-photos-ro-", dir=base_dir))
    os.chmod(tmp, 0o700)
    dst_db = tmp / "Photos.sqlite"
    dst_wal = tmp / "Photos.sqlite-wal"
    wal = db_path.with_name("Photos.sqlite-wal")
    conn: sqlite3.Connection | None = None
    try:
        last_err: Exception | None = None
        for attempt in range(3):
            pre_db = _stat_sig(db_path)
            pre_wal = _stat_sig(wal)
            shutil.copy2(db_path, dst_db)
            if pre_wal is not None and wal.exists():
                shutil.copy2(wal, dst_wal)
            elif dst_wal.exists():
                dst_wal.unlink()
            post_db = _stat_sig(db_path)
            post_wal = _stat_sig(wal)
            if pre_db != post_db or pre_wal != post_wal:
                last_err = None
                if attempt < 2:
                    time.sleep(0.05)
                continue
            try:
                candidate = sqlite3.connect(sqlite_ro_uri(dst_db), uri=True, timeout=10.0)
                candidate.execute("PRAGMA query_only = ON;")
                check_row = candidate.execute("PRAGMA quick_check(1);").fetchone()
                if check_row is None or str(check_row[0]).lower() != "ok":
                    candidate.close()
                    raise sqlite3.DatabaseError(f"quick_check failed: {check_row}")
                candidate.execute("SELECT 1 FROM Z_METADATA LIMIT 1;")
                conn = candidate
                break
            except sqlite3.DatabaseError as exc:
                last_err = exc
                if attempt < 2:
                    time.sleep(0.05)
        if conn is None:
            detail = f" ({last_err})" if last_err is not None else ""
            raise CanaryFailedError(
                "Photos.sqlite changed concurrently during WAL snapshot copy"
                f"{detail}; retry when Photos is idle"
            )
        try:
            yield conn
        finally:
            conn.close()
    except PermissionError as exc:
        raise TCCPermissionError(_tcc_fda_message(db_path)) from exc
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _tcc_fda_message(db_path: Path) -> str:
    return (
        f"Full Disk Access denied when reading {db_path}. If you recently upgraded Python "
        "or Homebrew packages, macOS may have invalidated the binary's TCC approval. "
        "Re-authorize Terminal / your Python wrapper in System Settings > Privacy & Security "
        "> Full Disk Access."
    )


def verify_photos_library_schema(
    library_path: Path, *, scratch_root: Path | None = None
) -> dict[str, Any]:
    """Validate required CoreData tables and extract the library UUID."""
    with open_photos_sqlite_readonly(library_path, scratch_root=scratch_root) as conn:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        tables = {str(row[0]) for row in rows}
        missing = sorted(REQUIRED_PHOTOS_TABLES - tables)
        if missing:
            raise CanaryFailedError(
                f"Photos.sqlite schema missing required tables: {', '.join(missing)}"
            )
        meta_row = conn.execute("SELECT Z_UUID FROM Z_METADATA LIMIT 1").fetchone()
        library_uuid = str(meta_row[0]) if meta_row and meta_row[0] else ""
        if not library_uuid:
            raise CanaryFailedError("Photos.sqlite Z_METADATA.Z_UUID is empty")
        asset_count = int(conn.execute("SELECT COUNT(*) FROM ZASSET").fetchone()[0])
    return {
        "library_uuid": library_uuid,
        "asset_count": asset_count,
        "tables": sorted(REQUIRED_PHOTOS_TABLES),
    }


def detect_system_photo_library() -> Path | None:
    """Resolve the active macOS System Photo Library path from photolibraryd preferences."""
    if sys.platform != "darwin":
        return None
    plist_candidates = [
        Path.home()
        / "Library"
        / "Containers"
        / "com.apple.Photos"
        / "Data"
        / "Library"
        / "Preferences"
        / "com.apple.Photos.plist",
        Path.home() / "Library" / "Preferences" / "com.apple.photolibraryd.plist",
    ]
    for candidate in plist_candidates:
        if not candidate.is_file():
            continue
        try:
            data = plistlib.loads(candidate.read_bytes())
        except Exception:
            continue
        for key in ("IPXDefaultLibraryURLBookmark", "PLSystemLibraryPath"):
            val = data.get(key)
            if isinstance(val, str) and val.endswith(".photoslibrary"):
                return Path(val)
    return None


def verify_system_photo_library(
    configured_library: Path, *, system_library: Path | None = None
) -> None:
    """Abort metadata write-back if configured library differs from macOS System Photo Library."""
    active = system_library if system_library is not None else detect_system_photo_library()
    if active is None:
        if sys.platform == "darwin":
            raise SystemLibraryMismatchError(
                "Could not determine active macOS System Photo Library; refusing write-back."
            )
        return
    if not configured_library.exists() or not active.exists():
        raise SystemLibraryMismatchError(
            "Cannot verify System Photo Library match: "
            f"configured={configured_library}, system={active}"
        )
    if not os.path.samefile(configured_library, active):
        raise SystemLibraryMismatchError(
            f"Configured library ({configured_library}) differs from macOS System Photo "
            f"Library ({active}). "
            "JXA and PhotoKit always mutate the System Photo Library; refusing write-back."
        )


def check_photos_automation_tcc() -> None:
    """Probe macOS Photos Automation permission and translate `-1743` errors clearly."""
    if sys.platform != "darwin":
        return
    try:
        osascript = resolve_trusted_binary("osascript")
        proc = subprocess.run(
            [osascript, "-l", "JavaScript", "-e", 'Application("Photos").name()'],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except (UnsafePathError, OSError, subprocess.TimeoutExpired) as exc:
        raise CanaryFailedError(f"osascript unavailable: {exc}") from exc
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        if "-1743" in err or "not authorized" in err.lower():
            raise TCCPermissionError(
                "Automation permission denied (-1743) for Photos.app. Enable access in "
                "System Settings > Privacy & Security > Automation."
            )
        raise CanaryFailedError(f"Photos Automation probe failed: {err}")


def check_osxphotos_cli() -> str:
    """Verify the external `osxphotos` binary exists and meets the minimum supported version."""
    try:
        binary = resolve_trusted_binary("osxphotos")
    except UnsafePathError as exc:
        raise CanaryFailedError(
            "osxphotos binary not found in trusted PATH directories. "
            "Install it via `pipx install osxphotos` or `uv tool install osxphotos`."
        ) from exc
    try:
        proc = subprocess.run(
            [binary, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise CanaryFailedError(f"osxphotos --version failed: {exc}") from exc
    output = (proc.stdout or proc.stderr).strip()
    match = _VERSION_RE.search(output)
    if proc.returncode != 0 or match is None:
        raise CanaryFailedError(f"Could not determine osxphotos version from output: {output!r}")
    version = tuple(int(part) for part in match.groups())
    if version < MIN_OSXPHOTOS_VERSION:
        min_str = ".".join(str(x) for x in MIN_OSXPHOTOS_VERSION)
        raise CanaryFailedError(f"osxphotos {output} is older than required minimum {min_str}")
    return output
