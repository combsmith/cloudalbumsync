"""Describe the layout of `Photos.sqlite` as JSON that is safe to post in public.

The manifest is built from an allow-list: names and declared types of the `Z*` tables and
columns, `PLModelVersion`, `PRAGMA user_version`, and the macOS version and build. Row values,
row counts, SQL defaults, index names and paths are never read into it. The schema is not
checked against the canary, because a schema that fails the canary is the one to report.
"""

from __future__ import annotations

import hashlib
import json
import platform
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import TypedDict

from ._safe_io import resolve_trusted_binary
from .canary import open_photos_sqlite_readonly
from .config import load_config
from .exceptions import (
    CanaryFailedError,
    CloudAlbumSyncError,
    ConfigError,
    TCCPermissionError,
    UnsafePathError,
)
from .photos_contract import parse_photos_model_version

FORMAT_VERSION = 1
SW_VERS_TIMEOUT_SECONDS = 3.0
_BUILD_RE = re.compile(r"[0-9]{1,3}[A-Z][0-9]{1,6}[a-z]?")
# RuntimeError covers a symlink loop in `Path.resolve`; ValueError covers malformed text.
_READ_ERRORS = (CloudAlbumSyncError, OSError, RuntimeError, ValueError, sqlite3.Error)

_CONFIG_MESSAGE = (
    "The configuration could not be loaded. Run `cas doctor` for the reason; "
    "its message can contain private paths."
)
_ACCESS_MESSAGE = (
    "Full Disk Access was denied when reading the Photos database. Run `cas doctor` for the "
    "binary to authorize; its message can contain private paths."
)
_DATABASE_MESSAGE = (
    "The Photos database could not be read. Run `cas doctor` for the reason; "
    "its message can contain private paths."
)


class SchemaLayout(TypedDict):
    """The fields covered by the digest."""

    photos_model_version: int | None
    tables: dict[str, dict[str, str]]
    user_version: int
    virtual_tables: list[str]


class SchemaManifest(SchemaLayout):
    """The whole report: the layout, its digest, and the macOS release it was read on."""

    digest: str
    format_version: int
    macos_build: str | None
    macos_version: str | None


def _read_model_version(conn: sqlite3.Connection) -> int | None:
    """Read the model version from the newest metadata row, the one osxphotos uses."""
    try:
        row = conn.execute(
            "SELECT Z_PLIST FROM Z_METADATA ORDER BY Z_VERSION DESC LIMIT 1"
        ).fetchone()
    except sqlite3.Error:
        return None
    return parse_photos_model_version(row[0]) if row is not None else None


def _read_columns(conn: sqlite3.Connection, table: str) -> dict[str, str]:
    rows = conn.execute("SELECT name, type FROM pragma_table_info(?)", (table,))
    return {str(name): str(declared) for name, declared in rows}


def _read_layout(conn: sqlite3.Connection) -> SchemaLayout:
    # Virtual tables are never introspected: on macOS 27 one needs Apple's private tokenizer.
    # SQLite always stores their SQL with this exact prefix.
    rows = conn.execute(
        "SELECT name, sql LIKE 'CREATE VIRTUAL TABLE %' FROM sqlite_master "
        "WHERE type = 'table' AND name GLOB 'Z*' ORDER BY name"
    ).fetchall()
    return {
        "photos_model_version": _read_model_version(conn),
        "tables": {str(name): _read_columns(conn, name) for name, virtual in rows if not virtual},
        "user_version": int(conn.execute("PRAGMA user_version").fetchone()[0]),
        "virtual_tables": [str(name) for name, virtual in rows if virtual],
    }


def _compact_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def layout_digest(layout: SchemaLayout) -> str:
    """Return the SHA-256 of the layout fields; the other fields of a manifest are ignored."""
    covered: SchemaLayout = {
        "photos_model_version": layout["photos_model_version"],
        "tables": layout["tables"],
        "user_version": layout["user_version"],
        "virtual_tables": layout["virtual_tables"],
    }
    return hashlib.sha256(_compact_json(covered).encode("ascii")).hexdigest()


def build_schema_manifest(
    conn: sqlite3.Connection,
    *,
    macos_version: str | None = None,
    macos_build: str | None = None,
) -> SchemaManifest:
    """Describe an open `Photos.sqlite`; the digest leaves out the macOS version and build."""
    layout = _read_layout(conn)
    return {
        **layout,
        "digest": layout_digest(layout),
        "format_version": FORMAT_VERSION,
        "macos_build": macos_build,
        "macos_version": macos_version,
    }


def _json_object(members: list[str]) -> str:
    return "{\n" + ",\n".join(members) + "\n}" if members else "{}"


def serialize_manifest(manifest: SchemaManifest) -> str:
    """Return sorted ASCII JSON with one table per line, short enough for a GitHub post."""
    members: list[str] = []
    for key, value in sorted(manifest.items()):
        if key == "tables":
            tables = sorted(manifest["tables"].items())
            text = _json_object([f"{_compact_json(n)}:{_compact_json(c)}" for n, c in tables])
        else:
            text = _compact_json(value)
        members.append(f"{_compact_json(key)}:{text}")
    return _json_object(members)


def _read_macos_build() -> str | None:
    try:
        proc = subprocess.run(
            [resolve_trusted_binary("sw_vers"), "-buildVersion"],
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=SW_VERS_TIMEOUT_SECONDS,
            check=False,
        )
    except (UnsafePathError, OSError, subprocess.SubprocessError, UnicodeError):
        return None
    build = proc.stdout.strip()
    return build if proc.returncode == 0 and _BUILD_RE.fullmatch(build) else None


def read_macos_version() -> tuple[str | None, str | None]:
    """Return the macOS version and build, each None when unknown or not on macOS."""
    if sys.platform != "darwin":
        return None, None
    return platform.mac_ver()[0] or None, _read_macos_build()


def render_schema_fingerprint(config_path: Path | None) -> str:
    """Return the report for the configured library.

    Every error is replaced by fixed text, because the original can quote the library path or
    the configuration file.
    """
    try:
        library_path = load_config(config_path).photos.library_path
    except _READ_ERRORS:
        raise ConfigError(_CONFIG_MESSAGE) from None
    macos_version, macos_build = read_macos_version()
    try:
        with open_photos_sqlite_readonly(library_path) as conn:
            manifest = build_schema_manifest(
                conn, macos_version=macos_version, macos_build=macos_build
            )
    except (TCCPermissionError, PermissionError):
        raise TCCPermissionError(_ACCESS_MESSAGE) from None
    except _READ_ERRORS:
        raise CanaryFailedError(_DATABASE_MESSAGE) from None
    return serialize_manifest(manifest)
