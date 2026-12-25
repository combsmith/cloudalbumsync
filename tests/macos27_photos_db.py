"""Importable builders for synthetic `Photos.sqlite` files shaped like macOS 27 libraries."""

from __future__ import annotations

import sqlite3
from pathlib import Path

CORE_DATA_FTS_TABLE = "Z_LeoLexeme_byContentFTS"
_CORE_DATA_FTS_SQL = (
    f"CREATE VIRTUAL TABLE {CORE_DATA_FTS_TABLE} USING fts5(ZCONTENT, "
    "tokenize = '_CoreDataTokenizer')"
)


def add_core_data_fts_table(db_file: Path) -> None:
    """Register an FTS5 table that uses Apple's private `_CoreDataTokenizer`.

    SQLite refuses `CREATE VIRTUAL TABLE` with an unknown tokenizer, so the schema row is
    written directly. Connections opened afterwards see the table but cannot load it.
    """
    conn = sqlite3.connect(db_file)
    try:
        conn.execute("PRAGMA writable_schema = ON;")
        conn.execute(
            "INSERT INTO sqlite_master (type, name, tbl_name, rootpage, sql) "
            "VALUES ('table', ?, ?, 0, ?)",
            (CORE_DATA_FTS_TABLE, CORE_DATA_FTS_TABLE, _CORE_DATA_FTS_SQL),
        )
        conn.commit()
    finally:
        conn.close()


def damage_table(db_file: Path, table: str) -> None:
    """Overwrite the root page of `table`; every connection to `db_file` must be closed."""
    conn = sqlite3.connect(db_file)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        page_size = int(conn.execute("PRAGMA page_size;").fetchone()[0])
        row = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = ?", (table,)).fetchone()
    finally:
        conn.close()
    with db_file.open("r+b") as handle:
        handle.seek((int(row[0]) - 1) * page_size)
        handle.write(b"\xff" * page_size)
