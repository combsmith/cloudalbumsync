"""Importable helpers for the `Photos.sqlite` layouts in `tests/fixtures/photos_schemas/`."""

from __future__ import annotations

import plistlib
import sqlite3
from collections.abc import Mapping
from pathlib import Path

from cloudalbumsync.schema_fingerprint import SchemaManifest
from scripts.photos_schema_fixture import FIXTURE_DIR, parse_fingerprint
from tests.macos27_photos_db import add_core_data_fts_table

Tables = Mapping[str, Mapping[str, str]]

FIXTURE_PATHS = sorted(FIXTURE_DIR.glob("*.json"), key=lambda path: (len(path.stem), path.stem))
MADE_UP_LIBRARY_UUID = "11111111-2222-3333-4444-555555555555"


def load_fixture(path: Path) -> SchemaManifest:
    return parse_fingerprint(path.read_text(encoding="utf-8"))


def create_tables(conn: sqlite3.Connection, tables: Tables) -> None:
    """Create empty tables; a fixture has no keys or defaults, so neither do these."""
    for table, columns in tables.items():
        body = ", ".join(f'"{name}" {declared}' for name, declared in columns.items())
        conn.execute(f'CREATE TABLE "{table}" ({body})')


def build_library(lib: Path, manifest: SchemaManifest) -> Path:
    """Create a library without photos from a fixture and return its database file.

    Virtual tables are listed by name only, so they are skipped. A layout with a full-text
    table gets the stand-in that uses Apple's private tokenizer.
    """
    db_file = lib / "database" / "Photos.sqlite"
    db_file.parent.mkdir(parents=True)
    plist = plistlib.dumps(
        {"PLModelVersion": manifest["photos_model_version"]}, fmt=plistlib.FMT_BINARY
    )
    conn = sqlite3.connect(db_file)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(f"PRAGMA user_version = {manifest['user_version']}")
        create_tables(conn, manifest["tables"])
        conn.execute(
            "INSERT INTO Z_METADATA (Z_VERSION, Z_UUID, Z_PLIST) VALUES (1, ?, ?)",
            (MADE_UP_LIBRARY_UUID, plist),
        )
        conn.commit()
    finally:
        conn.close()
    if any("FTS" in name for name in manifest["virtual_tables"]):
        add_core_data_fts_table(db_file)
    return db_file
