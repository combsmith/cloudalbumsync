#!/usr/bin/env python3
"""Turn a schema fingerprint or a local `Photos.sqlite` into a test fixture.

The source is the output of `cas doctor --schema-fingerprint` (a file, or `-` for standard
input) or a database file. Both are treated as untrusted: only names that are plain
identifiers, simple declared types and version numbers reach the fixture.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, cast

from cloudalbumsync.canary import _open_wal_copy
from cloudalbumsync.exceptions import CloudAlbumSyncError
from cloudalbumsync.schema_fingerprint import (
    FORMAT_VERSION,
    SchemaManifest,
    build_schema_manifest,
    layout_digest,
    serialize_manifest,
)

FIXTURE_DIR = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "photos_schemas"
_SQLITE_MAGIC = b"SQLite format 3\x00"
_TABLE_RE = re.compile(r"Z[A-Za-z0-9_]*")
_COLUMN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TYPE_RE = re.compile(r"(?:[A-Z]+(?:\([0-9]+\))?)?")
_MACOS_VERSION_RE = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,3}){0,2}")
_MACOS_BUILD_RE = re.compile(r"[0-9]{1,3}[A-Z][0-9]{1,6}[a-z]?")


class FixtureError(ValueError):
    """The source cannot become a fixture."""


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise FixtureError(message)


def _require_match(pattern: re.Pattern[str], value: object, what: str) -> None:
    ok = isinstance(value, str) and pattern.fullmatch(value) is not None
    _require(ok, f"{what} is not allowed: {ascii(value)[:80]}")


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_keys(data: dict[str, Any]) -> None:
    expected = SchemaManifest.__annotations__.keys()
    unknown = ", ".join(ascii(key)[:80] for key in sorted(data.keys() - expected))
    _require(not unknown, f"unknown keys: {unknown}")
    missing = ", ".join(sorted(expected - data.keys()))
    _require(not missing, f"missing keys: {missing}")


def _check_versions(data: dict[str, Any]) -> None:
    version = data["format_version"]
    _require(
        _is_int(version) and version == FORMAT_VERSION, f"format_version must be {FORMAT_VERSION}"
    )
    model = data["photos_model_version"]
    _require(
        _is_int(model) and model > 0,
        "photos_model_version must be a positive number, because it names the fixture",
    )
    _require(_is_int(data["user_version"]), "user_version must be a whole number")
    for key, pattern in (("macos_version", _MACOS_VERSION_RE), ("macos_build", _MACOS_BUILD_RE)):
        if data[key] is not None:
            _require_match(pattern, data[key], key)


def _check_tables(tables: object) -> None:
    if not isinstance(tables, dict) or not tables:
        raise FixtureError("tables must be a JSON object with at least one table")
    for table, columns in tables.items():
        _require_match(_TABLE_RE, table, "table name")
        if not isinstance(columns, dict):
            raise FixtureError(f"columns of {table} must be a JSON object")
        for column, declared in columns.items():
            _require_match(_COLUMN_RE, column, f"column name in {table}")
            _require_match(_TYPE_RE, declared, f"declared type of {table}.{column}")


def _check_virtual_tables(names: object, tables: dict[str, Any]) -> None:
    if not isinstance(names, list):
        raise FixtureError("virtual_tables must be a JSON list")
    for name in names:
        _require_match(_TABLE_RE, name, "virtual table name")
    _require(names == sorted(set(names)), "virtual_tables must be sorted and without repeats")
    _require(not tables.keys() & set(names), "a virtual table is also in tables")


def validate_manifest(data: object) -> SchemaManifest:
    """Return `data` as a manifest, or raise `FixtureError` if anything in it is unexpected."""
    if not isinstance(data, dict):
        raise FixtureError("a fingerprint must be a JSON object")
    _check_keys(data)
    _check_versions(data)
    _check_tables(data["tables"])
    _check_virtual_tables(data["virtual_tables"], data["tables"])
    manifest = cast(SchemaManifest, data)
    _require(
        manifest["digest"] == layout_digest(manifest),
        "digest does not match; the fingerprint was altered or is incomplete",
    )
    return manifest


def _unique_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    members = dict(pairs)
    _require(len(members) == len(pairs), "duplicate key in the JSON text")
    return members


def parse_fingerprint(text: str) -> SchemaManifest:
    """Parse and validate the output of `cas doctor --schema-fingerprint`."""
    try:
        data = json.loads(text, object_pairs_hook=_unique_members)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise FixtureError("the fingerprint is not valid JSON") from exc
    return validate_manifest(data)


def read_database(db_path: Path) -> SchemaManifest:
    """Fingerprint a private copy of a database and its `-wal` file.

    The macOS version stays empty: the file may come from another Mac.
    """
    with _open_wal_copy(db_path) as conn:
        return validate_manifest(build_schema_manifest(conn))


def load_source(source: str) -> SchemaManifest:
    """Read a fingerprint from standard input (`-`) or a file, or fingerprint a database."""
    if source == "-":
        return parse_fingerprint(sys.stdin.read())
    path = Path(source)
    with path.open("rb") as handle:
        is_database = handle.read(len(_SQLITE_MAGIC)) == _SQLITE_MAGIC
    return read_database(path) if is_database else parse_fingerprint(path.read_text("utf-8"))


def write_fixture(manifest: SchemaManifest, output_dir: Path, *, force: bool = False) -> Path:
    """Write the fixture exactly as the command prints it, named after the model version."""
    path = output_dir / f"{manifest['photos_model_version']}.json"
    try:
        with path.open("w" if force else "x", encoding="utf-8", newline="\n") as handle:
            handle.write(serialize_manifest(manifest) + "\n")
    except FileExistsError as exc:
        raise FixtureError(f"{path.name} already exists; use --force to replace it") from exc
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create a Photos schema test fixture.")
    parser.add_argument(
        "source", help="Fingerprint file, `-` for standard input, or a Photos.sqlite file."
    )
    parser.add_argument("--output-dir", type=Path, default=FIXTURE_DIR, help="Fixture folder.")
    parser.add_argument("--force", action="store_true", help="Replace an existing fixture.")
    args = parser.parse_args(argv)
    try:
        path = write_fixture(load_source(args.source), args.output_dir, force=args.force)
    except (CloudAlbumSyncError, OSError, ValueError, sqlite3.Error) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote {path}. Add its source to the README in that folder.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
