#!/usr/bin/env python3
"""Compare how Photos marks its originals with the files that are on disk.

Prints one JSON document with counts for a Photos library: the availability values in the
database, whether the file of each main original exists, and whether `osxphotos query --missing`
agrees. osxphotos reads the same database column, so only the file is independent evidence.

The library is only read. The document holds numbers, column values and versions; every error is
fixed text, because the original error can quote the library path or a file name.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from cloudalbumsync._safe_io import PinnedDir, resolve_trusted_binary
from cloudalbumsync.canary import open_photos_sqlite_readonly
from cloudalbumsync.exceptions import CloudAlbumSyncError, TCCPermissionError, UnsafePathError
from cloudalbumsync.photos_contract import read_photos_model_version
from cloudalbumsync.schema_fingerprint import read_macos_version

FORMAT_VERSION = 1
QUERY_TIMEOUT_SECONDS = 1800.0
VERSION_TIMEOUT_SECONDS = 30.0
# `ZASSET.ZSAVEDASSETTYPE` of a file that was not copied into the library.
REFERENCED_FILE = 10
NEEDED_COLUMNS: Mapping[str, tuple[str, ...]] = {
    "ZASSET": (
        "Z_PK",
        "ZUUID",
        "ZTRASHEDSTATE",
        "ZDIRECTORY",
        "ZFILENAME",
        "ZSAVEDASSETTYPE",
        "ZMOMENTSHARE",
    ),
    "ZADDITIONALASSETATTRIBUTES": (
        "ZASSET",
        "ZORIGINALFILESIZE",
        "ZSYNDICATIONIDENTIFIER",
        "ZSYNDICATIONHISTORY",
    ),
    "ZINTERNALRESOURCE": (
        "ZASSET",
        "ZRESOURCETYPE",
        "ZDATASTORESUBTYPE",
        "ZLOCALAVAILABILITY",
        "ZREMOTEAVAILABILITY",
        "ZDATALENGTH",
    ),
}
_UUID_RE = re.compile(r"[0-9A-F]{8}(?:-[0-9A-F]{4}){3}-[0-9A-F]{12}")
_VERSION_RE = re.compile(r"\b[0-9]{1,6}(?:\.[0-9]{1,6}){2}\b")
# RuntimeError covers a symlink loop in `Path.resolve`; ValueError covers malformed text.
_READ_ERRORS = (CloudAlbumSyncError, OSError, RuntimeError, ValueError, sqlite3.Error)

_ACCESS_MESSAGE = (
    "Access to the Photos library was denied. Allow Full Disk Access for the terminal in "
    "System Settings > Privacy & Security, then try again."
)
_DATABASE_MESSAGE = (
    "The Photos database could not be read. Check that --library is a Photos library, and try "
    "again when Photos is idle."
)
_ORIGINALS_MESSAGE = "The library has no readable `originals` folder, so no file can be checked."

_RESOURCES_SQL = """
    SELECT r.ZRESOURCETYPE, r.ZDATASTORESUBTYPE, r.ZLOCALAVAILABILITY, r.ZREMOTEAVAILABILITY,
           COUNT(*), COALESCE(SUM(r.ZDATALENGTH), 0)
    FROM ZINTERNALRESOURCE r JOIN ZASSET a ON a.Z_PK = r.ZASSET
    WHERE a.ZTRASHEDSTATE = 0
    GROUP BY 1, 2, 3, 4
"""
_MAIN_ORIGINALS_SQL = """
    SELECT a.ZUUID, r.ZLOCALAVAILABILITY, r.ZDATALENGTH, x.ZORIGINALFILESIZE,
           a.ZDIRECTORY, a.ZFILENAME, a.ZSAVEDASSETTYPE, a.ZMOMENTSHARE IS NOT NULL,
           x.ZSYNDICATIONIDENTIFIER IS NOT NULL AND x.ZSYNDICATIONHISTORY = 0
    FROM ZINTERNALRESOURCE r JOIN ZASSET a ON a.Z_PK = r.ZASSET
    LEFT JOIN ZADDITIONALASSETATTRIBUTES x ON x.ZASSET = a.Z_PK
    WHERE a.ZTRASHEDSTATE = 0 AND r.ZDATASTORESUBTYPE = 1
"""
_WITHOUT_MAIN_SQL = """
    SELECT COUNT(*) FROM ZASSET a
    WHERE a.ZTRASHEDSTATE = 0 AND NOT EXISTS (
        SELECT 1 FROM ZINTERNALRESOURCE r WHERE r.ZASSET = a.Z_PK AND r.ZDATASTORESUBTYPE = 1
    )
"""


class ReportError(Exception):
    """The report cannot be made; the message never holds private data."""


class OsxphotosError(Exception):
    """osxphotos gave no usable answer; the message is one fixed word for the report."""


@dataclass(frozen=True, slots=True)
class ResourceGroup:
    """Resources that share the same type, subtype and availability values."""

    values: tuple[int | None, int | None, int | None, int | None]
    count: int
    data_length: int


@dataclass(frozen=True, slots=True)
class MainOriginal:
    """One main original. The UUID, folder and file name must never reach the output."""

    uuid: str
    local_availability: int | None
    data_length: int | None
    original_file_size: int | None
    directory: object
    filename: object
    referenced: bool
    shared_moment: bool
    shared_with_you: bool


@dataclass(frozen=True, slots=True)
class LibraryData:
    """Everything the report needs from the database, read in one transaction."""

    groups: list[ResourceGroup]
    originals: list[MainOriginal]
    without_main_original: int
    model_version: int | None


def _number(value: object) -> int | None:
    """Return a whole number or None; text could be private, so it is refused."""
    if value is not None and not isinstance(value, int):
        raise ReportError("The Photos database has a value that is not a whole number.")
    return value


def _require_columns(conn: sqlite3.Connection) -> None:
    missing: list[str] = []
    for table, columns in NEEDED_COLUMNS.items():
        rows = conn.execute("SELECT name FROM pragma_table_info(?)", (table,))
        present = {str(row[0]) for row in rows}
        missing += [f"{table}.{column}" for column in columns if column not in present]
    if missing:
        raise ReportError(f"The Photos database has no {', '.join(missing)}.")


def _resource_group(row: tuple[Any, ...]) -> ResourceGroup:
    resource_type, subtype, local, remote, count, length = map(_number, row)
    return ResourceGroup((resource_type, subtype, local, remote), count or 0, length or 0)


def _main_original(row: tuple[Any, ...]) -> MainOriginal:
    uuid, local, length, size, directory, filename, saved_type, moment, shared_with_you = row
    return MainOriginal(
        uuid=str(uuid).upper(),
        local_availability=_number(local),
        data_length=_number(length),
        original_file_size=_number(size),
        directory=directory,
        filename=filename,
        referenced=saved_type == REFERENCED_FILE
        or (isinstance(directory, str) and directory.startswith("/")),
        shared_moment=bool(moment),
        shared_with_you=bool(shared_with_you),
    )


def read_library(library: Path) -> LibraryData:
    """Read the database, then close it before the slower file and osxphotos checks."""
    try:
        with open_photos_sqlite_readonly(library) as conn:
            _require_columns(conn)
            conn.execute("BEGIN")  # All queries see the same state while Photos is running.
            return LibraryData(
                groups=[_resource_group(row) for row in conn.execute(_RESOURCES_SQL)],
                originals=[_main_original(row) for row in conn.execute(_MAIN_ORIGINALS_SQL)],
                without_main_original=int(conn.execute(_WITHOUT_MAIN_SQL).fetchone()[0]),
                model_version=read_photos_model_version(conn),
            )
    except (TCCPermissionError, PermissionError):
        raise ReportError(_ACCESS_MESSAGE) from None
    except _READ_ERRORS:
        raise ReportError(_DATABASE_MESSAGE) from None


def _relative_path(original: MainOriginal) -> str | None:
    """Return the path inside `originals`, or None if the database value is not safe to use."""
    directory, filename = original.directory, original.filename
    if not isinstance(directory, str) or not isinstance(filename, str):
        return None
    if filename in ("", ".", "..") or "/" in filename or "\0" in directory + filename:
        return None
    if directory.startswith("/"):
        return None
    if directory and any(part in ("", ".", "..") for part in directory.split("/")):
        return None
    return os.path.join(directory, filename)


def check_file(root: PinnedDir, original: MainOriginal) -> str:
    """Tell whether the file exists, without opening it or following a link to it."""
    relative = _relative_path(original)
    if relative is None:
        return "unsafe_path"
    current = root
    try:
        parts = relative.split(os.sep)
        for component in parts[:-1]:
            next_dir = current.subdir(component)
            if current is not root:
                current.close()
            current = next_dir
        stat_result = current.lstat(parts[-1])
        if stat_result is None:
            return "missing"
        mode = stat_result.st_mode
    except UnsafePathError:
        return "unsafe_path"
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except OSError:
        return "unreadable"
    finally:
        if current is not root:
            current.close()
    return "present" if stat.S_ISREG(mode) else "not_a_file"


def _outside_location(original: MainOriginal) -> str | None:
    if original.referenced:
        return "referenced"
    return "shared_with_you" if original.shared_with_you else None


def _require_originals_folder(originals: Path) -> None:
    try:
        with os.scandir(originals):
            return
    except PermissionError:
        raise ReportError(_ACCESS_MESSAGE) from None
    except OSError:
        raise ReportError(_ORIGINALS_MESSAGE) from None


def _sort_key(values: Iterable[int | str | None]) -> list[tuple[bool, int, str]]:
    """Order numbers before empty values."""
    return [(v is None, v if isinstance(v, int) else 0, str(v)) for v in values]


def _count_rows(counts: Counter[tuple[int | None, str]], name: str) -> list[dict[str, Any]]:
    return [
        {"local_availability": local, name: result, "count": counts[local, result]}
        for local, result in sorted(counts, key=_sort_key)
    ]


def _open_originals_dir(folder: Path) -> PinnedDir:
    _require_originals_folder(folder)
    try:
        # Resolve only parent so `/var -> /private/var` works on macOS while `originals`
        # itself stays guarded by `O_NOFOLLOW`.
        return PinnedDir(folder.parent.resolve() / folder.name)
    except PermissionError:
        raise ReportError(_ACCESS_MESSAGE) from None
    except _READ_ERRORS:
        raise ReportError(_ORIGINALS_MESSAGE) from None


def compare_with_disk(library: Path, originals: Iterable[MainOriginal]) -> dict[str, Any]:
    """Count each local availability value together with what was found on disk."""
    folder = library / "originals"
    files: Counter[tuple[int | None, str]] = Counter()
    outside: Counter[tuple[int | None, str]] = Counter()
    with _open_originals_dir(folder) as root:
        for original in originals:
            local = original.local_availability
            location = _outside_location(original)
            result = check_file(root, original) if location is None else ""
            # A photo of a shared moment can be in either place.
            if result == "missing" and original.shared_moment:
                location = "shared_moment"
            if location is None:
                files[local, result] += 1
            else:
                outside[local, location] += 1
    return {
        "files": _count_rows(files, "file"),
        "outside_originals_folder": _count_rows(outside, "location"),
    }


def _length_problem(original: MainOriginal) -> str | None:
    if original.data_length is None:
        return "empty"
    if original.data_length == 0:
        return "zero"
    if original.original_file_size is None:
        return "original_file_size_empty"
    if original.data_length != original.original_file_size:
        return "differs_from_original_file_size"
    return None


def count_length_problems(originals: Iterable[MainOriginal]) -> dict[str, int]:
    """Count main originals whose size is unusable; each is counted under one reason."""
    counts = Counter(_length_problem(original) for original in originals)
    names = ("empty", "zero", "differs_from_original_file_size", "original_file_size_empty")
    return {name: counts[name] for name in names}


def _run_osxphotos(arguments: list[str], timeout: float) -> str:
    try:
        proc = subprocess.run(
            [resolve_trusted_binary("osxphotos"), *arguments],
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except UnsafePathError:
        raise OsxphotosError("not_installed") from None
    except subprocess.TimeoutExpired:
        raise OsxphotosError("timeout") from None
    except (OSError, subprocess.SubprocessError):
        raise OsxphotosError("failed") from None
    if proc.returncode != 0:
        raise OsxphotosError("failed")
    return proc.stdout


def read_osxphotos_version() -> str | None:
    """Return only the version number; the full output also names the Python path."""
    try:
        match = _VERSION_RE.search(_run_osxphotos(["--version"], VERSION_TIMEOUT_SECONDS))
    except OsxphotosError:
        return None
    return match[0] if match else None


def _query_missing_uuids(library: Path) -> set[str]:
    arguments = ["query", "--library", str(library), "--missing", "--field", "uuid", "{uuid}"]
    lines = _run_osxphotos(arguments, QUERY_TIMEOUT_SECONDS).upper().split()
    # The first line is the CSV header. Anything else unexpected would make the counts wrong.
    if lines[:1] != ["UUID"] or not all(_UUID_RE.fullmatch(line) for line in lines[1:]):
        raise OsxphotosError("unexpected_output")
    return set(lines[1:])


def compare_with_osxphotos(library: Path, originals: Iterable[MainOriginal]) -> dict[str, Any]:
    """Compare the missing main originals with `osxphotos query --missing`, by UUID."""
    try:
        reported = _query_missing_uuids(library)
    except OsxphotosError as exc:
        return {"status": "not_available", "reason": str(exc)}
    known: set[str] = set()
    missing: set[str] = set()
    for original in originals:
        known.add(original.uuid)
        if original.local_availability != 1:
            missing.add(original.uuid)
    return {
        "status": "ok",
        "both": len(missing & reported),
        "database_only": len(missing - reported),
        "osxphotos_only": len((reported & known) - missing),
        "without_main_original": len(reported - known),
    }


def _resource_row(group: ResourceGroup) -> dict[str, int | None]:
    resource_type, subtype, local, remote = group.values
    return {
        "resource_type": resource_type,
        "data_store_subtype": subtype,
        "local_availability": local,
        "remote_availability": remote,
        "count": group.count,
        "data_length": group.data_length,
    }


def build_report(library: Path) -> dict[str, Any]:
    """Collect the whole report for one library."""
    data = read_library(library)
    disk = compare_with_disk(library, data.originals)
    macos_version, macos_build = read_macos_version()
    return {
        "format_version": FORMAT_VERSION,
        "versions": {
            "macos_build": macos_build,
            "macos_version": macos_version,
            "osxphotos": read_osxphotos_version(),
            "photos_model_version": data.model_version,
        },
        "resources": [
            _resource_row(group)
            for group in sorted(data.groups, key=lambda group: _sort_key(group.values))
        ],
        "main_originals": {
            "count": len(data.originals),
            **disk,
            "data_length": count_length_problems(data.originals),
        },
        "osxphotos_missing": compare_with_osxphotos(library, data.originals),
        "photos_without_main_original": data.without_main_original,
    }


def _without_amounts(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in row.items() if k not in ("count", "data_length")} for row in rows]


def build_fixture(report: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only the value combinations and the versions of a report."""
    main = report["main_originals"]
    return {
        "format_version": report["format_version"],
        "versions": report["versions"],
        "resources": _without_amounts(report["resources"]),
        "main_originals": {
            name: _without_amounts(main[name]) for name in ("files", "outside_originals_folder")
        },
    }


def _dir_inside_by_fd(parent_fd: int, library_fd: int) -> bool:
    """Return True if `parent_fd` is `library_fd` or a descendant of it, walking `..`."""
    lib_stat = os.fstat(library_fd)
    target = (lib_stat.st_dev, lib_stat.st_ino)
    cur_fd = os.dup(parent_fd)
    try:
        while True:
            cur_stat = os.fstat(cur_fd)
            cur_id = (cur_stat.st_dev, cur_stat.st_ino)
            if cur_id == target:
                return True
            flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
            next_fd = os.open("..", flags, dir_fd=cur_fd)
            next_stat = os.fstat(next_fd)
            if (next_stat.st_dev, next_stat.st_ino) == cur_id:
                os.close(next_fd)
                return False
            os.close(cur_fd)
            cur_fd = next_fd
    finally:
        os.close(cur_fd)


def open_fixture_target(path: Path, library: Path, *, force: bool) -> tuple[PinnedDir, str]:
    """Validate and pin the fixture parent before the slow part of the report starts."""
    try:
        if path.name in ("", ".", ".."):
            raise ReportError("The fixture file could not be written.")
        parent_raw = path.parent.resolve()
        lib_raw = library.resolve()
        if not parent_raw.is_dir():
            raise ReportError("The fixture could not be written: its folder does not exist.")
        parent = PinnedDir(parent_raw)
    except ReportError:
        raise
    except (CloudAlbumSyncError, OSError, RuntimeError, ValueError):
        raise ReportError("The fixture path cannot be used.") from None
    try:
        inside = (parent_raw / path.name).is_relative_to(lib_raw)
        if not inside and lib_raw.is_dir():
            with PinnedDir(lib_raw) as lib_pin:
                inside = _dir_inside_by_fd(parent._require_fd(), lib_pin._require_fd())
        if inside:
            raise ReportError("The fixture must not be written inside the library.")
        if parent.lstat(path.name) is not None and not force:
            raise ReportError("The fixture file already exists; use --force to replace it.")
    except ReportError:
        parent.close()
        raise
    except (CloudAlbumSyncError, OSError, RuntimeError, ValueError):
        parent.close()
        raise ReportError("The fixture path cannot be used.") from None
    return parent, path.name


def write_fixture(parent: PinnedDir, name: str, report: Mapping[str, Any], *, force: bool) -> None:
    """Write the fixture through the validated `PinnedDir` without following symlinks."""
    payload = json.dumps(build_fixture(report), indent=2) + "\n"
    try:
        if force:
            parent.write_atomic(name, payload, mode=0o600)
        else:
            flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            fd = os.open(name, flags, 0o600, dir_fd=parent._require_fd())
            try:
                handle = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
            except BaseException:
                os.close(fd)
                raise
            with handle:
                handle.write(payload)
    except (CloudAlbumSyncError, OSError, RuntimeError, ValueError):
        raise ReportError("The fixture file could not be written.") from None


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        """Replace the message: it repeats arguments, such as parts of an unquoted path."""
        self.print_usage(sys.stderr)
        self.exit(2, "ERROR: wrong arguments; put quotes around a path that contains spaces\n")


def _parse_arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = _Parser(description="Compare Photos availability values with the files on disk.")
    parser.add_argument("--library", type=Path, required=True, help="Photos library to read.")
    parser.add_argument(
        "--fixture",
        type=Path,
        help="Also write the value combinations and versions, without counts, to this file.",
    )
    parser.add_argument("--force", action="store_true", help="Replace an existing fixture file.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_arguments(argv)
    library = args.library.absolute()
    parent: PinnedDir | None = None
    fixture_name = ""
    try:
        if args.fixture is not None:
            parent, fixture_name = open_fixture_target(args.fixture, library, force=args.force)
        report = build_report(library)
        if parent is not None:
            write_fixture(parent, fixture_name, report, force=args.force)
    except ReportError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        if parent is not None:
            parent.close()
    print(json.dumps(report, indent=2))
    if args.fixture is not None:
        print("Wrote the fixture. Add its source to the README in its folder.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
