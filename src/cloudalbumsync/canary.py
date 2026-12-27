"""Preflight canaries for Photos.sqlite WAL safety, TCC permissions, and osxphotos."""

from __future__ import annotations

import contextlib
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

from ._safe_io import PinnedDir, resolve_trusted_binary, sqlite_ro_uri
from .exceptions import (
    CanaryFailedError,
    SystemLibraryMismatchError,
    TCCPermissionError,
    UnsafePathError,
)
from .photos_contract import find_missing_schema_items, read_photos_model_version

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
# Tables checked for damage in a WAL copy; `photos_contract` lists all that a sync needs.
REQUIRED_PHOTOS_TABLES = frozenset({"ZASSET", "ZADDITIONALASSETATTRIBUTES", "Z_METADATA"})
MIN_OSXPHOTOS_VERSION = (0, 68, 0)
# First version whose `--touch-file` records `--sidecar-template` files in `export.db`. Without
# that row, a sidecar is never pruned from the spool.
MIN_OSXPHOTOS_VERSION_NO_PERSON_NAMES = (0, 74, 2)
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
        # A missing `Z_METADATA` is left for `verify_photos_library_schema` to report by name.
        has_metadata = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'Z_METADATA'"
        ).fetchone()
        if has_metadata is not None:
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


def _copy_source_file(src: PinnedDir, dst: PinnedDir, name: str) -> None:
    """Copy one regular file without following symlinks; a missing source leaves no copy."""
    dst.unlink(name)
    try:
        # Ownership and link count are not checked: libraries on external volumes may differ.
        with src.open_bytes(name, check_owner=False, check_nlink=False) as reader:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC
            fd = os.open(name, flags, 0o600, dir_fd=dst._require_fd())
            with os.fdopen(fd, "wb") as writer:
                shutil.copyfileobj(reader, writer)
    except FileNotFoundError:
        return


def _copy_database_files(db_path: Path, tmp: Path) -> None:
    with PinnedDir(db_path.parent.resolve()) as src, PinnedDir(tmp.resolve()) as dst:
        _copy_source_file(src, dst, db_path.name)
        _copy_source_file(src, dst, f"{db_path.name}-wal")
        # SQLite rebuilds `-shm` from the WAL, so an unreadable one must not block the copy.
        with contextlib.suppress(PermissionError):
            _copy_source_file(src, dst, f"{db_path.name}-shm")


def _quick_check(conn: sqlite3.Connection, table: str | None = None) -> None:
    """Run `PRAGMA quick_check` on the whole database, or on one table and its indexes."""
    scope = table if table is not None else "whole database"
    try:
        row = conn.execute(f"PRAGMA quick_check({table if table is not None else 1});").fetchone()
    except sqlite3.OperationalError:
        raise  # Not evidence of damage (unknown tokenizer, I/O error, lock).
    except sqlite3.DatabaseError as exc:
        raise sqlite3.DatabaseError(f"integrity check failed ({scope}): {exc}") from exc
    if row is None or str(row[0]).lower() != "ok":
        detail = row[0] if row is not None else "no result"
        raise sqlite3.DatabaseError(f"integrity check failed ({scope}): {detail}")


def _check_integrity(conn: sqlite3.Connection) -> None:
    """Check the whole database, or only the required tables if a tokenizer is unavailable.

    macOS 27 libraries contain an FTS5 table that uses Apple's private `_CoreDataTokenizer`,
    which makes the whole-database check fail on an undamaged file.
    """
    try:
        _quick_check(conn)
        return
    except sqlite3.OperationalError as exc:
        # SQLite builds word this differently: "no such tokenizer" vs "vtable constructor failed".
        message = str(exc).lower()
        if "no such tokenizer" not in message and "vtable constructor failed" not in message:
            raise
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    # Absent tables are skipped here; `verify_photos_library_schema` reports them by name.
    for table in sorted(REQUIRED_PHOTOS_TABLES & {str(row[0]) for row in rows}):
        _quick_check(conn, table)


def _connect_verified_copy(dst_db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(sqlite_ro_uri(dst_db), uri=True, timeout=10.0)
    try:
        conn.execute("PRAGMA query_only = ON;")
        _check_integrity(conn)
        # A missing `Z_METADATA` is left for `verify_photos_library_schema` to report by name.
        has_metadata = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'Z_METADATA'"
        ).fetchone()
        if has_metadata is not None:
            conn.execute("SELECT 1 FROM Z_METADATA LIMIT 1;")
    except BaseException:
        conn.close()
        raise
    return conn


def _snapshot_with_retry(db_path: Path, tmp: Path) -> sqlite3.Connection:
    """Copy and verify the database, trying three times; report why the last attempt failed."""
    wal = db_path.with_name(f"{db_path.name}-wal")
    last_err: sqlite3.DatabaseError | None = None
    for attempt in range(3):
        if attempt > 0:
            time.sleep(0.05)
        before = (_stat_sig(db_path), _stat_sig(wal))
        _copy_database_files(db_path, tmp)
        if before != (_stat_sig(db_path), _stat_sig(wal)):
            last_err = None
            continue
        try:
            return _connect_verified_copy(tmp / db_path.name)
        except sqlite3.DatabaseError as exc:
            last_err = exc
    if last_err is None:
        raise CanaryFailedError(
            "Photos.sqlite changed concurrently during WAL snapshot copy; retry when Photos is idle"
        )
    raise CanaryFailedError(f"Photos.sqlite snapshot copy is unusable: {last_err}") from last_err


@contextmanager
def _open_wal_copy(
    db_path: Path, *, scratch_root: Path | None = None
) -> Iterator[sqlite3.Connection]:
    base_dir = str(scratch_root) if scratch_root is not None else None
    tmp = Path(tempfile.mkdtemp(prefix="cas-photos-ro-", dir=base_dir))
    try:
        os.chmod(tmp, 0o700)
        try:
            conn = _snapshot_with_retry(db_path, tmp)
        except UnsafePathError as exc:
            raise CanaryFailedError(f"Photos.sqlite snapshot copy refused: {exc}") from exc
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
        f"Full Disk Access denied when reading {db_path}. Run `cas doctor` for the exact "
        "binary to re-authorize in System Settings > Privacy & Security > Full Disk Access. "
        "Python or Homebrew upgrades can invalidate the earlier approval."
    )


def _require_schema_contract(conn: sqlite3.Connection) -> None:
    missing = find_missing_schema_items(conn)
    if not missing:
        return
    parts: list[str] = []
    if missing.tables:
        parts.append(f"missing required tables: {', '.join(missing.tables)}")
    if missing.columns:
        parts.append(f"missing required columns: {', '.join(missing.columns)}")
    version = read_photos_model_version(conn)
    suffix = f" (Photos model version {version})" if version is not None else ""
    raise CanaryFailedError(
        f"Photos.sqlite schema {'; '.join(parts)}{suffix}. A macOS update may have changed the "
        "Photos database; check for a newer cloudalbumsync release. If there is none, run "
        "`cas doctor --schema-fingerprint` (with the same --profile or --config that failed) "
        "and share the result at "
        "https://github.com/combsmith/cloudalbumsync/discussions (it holds no personal data)."
    )


def verify_photos_library_schema(
    library_path: Path, *, scratch_root: Path | None = None
) -> dict[str, Any]:
    """Validate the required Core Data tables and columns and extract the library UUID."""
    with open_photos_sqlite_readonly(library_path, scratch_root=scratch_root) as conn:
        _require_schema_contract(conn)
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
    try:
        home = Path.home()
    except (OSError, RuntimeError):
        return None
    plist_candidates = [
        home
        / "Library"
        / "Containers"
        / "com.apple.Photos"
        / "Data"
        / "Library"
        / "Preferences"
        / "com.apple.Photos.plist",
        home / "Library" / "Preferences" / "com.apple.photolibraryd.plist",
    ]
    for candidate in plist_candidates:
        if not candidate.is_file():
            continue
        try:
            data = plistlib.loads(candidate.read_bytes())
        except Exception:
            continue
        if not isinstance(data, dict):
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


def _require_osxphotos_version(
    version: tuple[int, ...], output: str, *, xmp_person_names: bool
) -> None:
    minimum = MIN_OSXPHOTOS_VERSION if xmp_person_names else MIN_OSXPHOTOS_VERSION_NO_PERSON_NAMES
    if version >= minimum:
        return
    min_str = ".".join(str(x) for x in minimum)
    message = f"osxphotos {output} is older than required minimum {min_str}"
    if not xmp_person_names:
        message += (
            " for `spool.xmp_person_names: false`. Upgrade osxphotos, or set it to true to write "
            "person names again"
        )
    raise CanaryFailedError(message)


def check_osxphotos_cli(*, xmp_person_names: bool = True) -> str:
    """Verify the external `osxphotos` binary exists and meets the minimum supported version.

    The minimum is higher when `spool.xmp_person_names` is off.
    """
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
    _require_osxphotos_version(version, output, xmp_person_names=xmp_person_names)
    return output
