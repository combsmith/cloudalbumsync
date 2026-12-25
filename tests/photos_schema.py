"""Importable builder for synthetic `Photos.sqlite` tables shaped like a real library.

The columns are written out here instead of being derived from `photos_contract`, so that a
change to the contract has to be made on purpose in both places.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping

Schema = Mapping[str, tuple[str, ...]]

PHOTOS_SCHEMA: dict[str, tuple[str, ...]] = {
    "ZASSET": (
        "Z_PK",
        "ZUUID",
        "ZDATECREATED",
        "ZMODIFICATIONDATE",
        "ZADJUSTMENTTIMESTAMP",
        "ZFAVORITE",
        "ZHIDDEN",
        "ZTRASHEDSTATE",
        "ZVISIBILITYSTATE",
        "ZAVALANCHEUUID",
        "ZAVALANCHEPICKTYPE",
        "ZKIND",
        "ZKINDSUBTYPE",
        "ZDIRECTORY",
        "ZFILENAME",
    ),
    "ZADDITIONALASSETATTRIBUTES": ("Z_PK", "ZASSET", "ZORIGINALFILENAME", "ZTIMEZONEOFFSET"),
    "ZGENERICALBUM": ("Z_PK", "ZUUID", "ZTITLE", "ZKIND", "ZTRASHEDSTATE", "ZPARENTFOLDER"),
    "ZKEYWORD": ("Z_PK", "ZTITLE"),
    "ZINTERNALRESOURCE": (
        "Z_PK",
        "ZASSET",
        "ZRESOURCETYPE",
        "ZDATASTORESUBTYPE",
        "ZLOCALAVAILABILITY",
    ),
    "Z_METADATA": ("Z_VERSION", "Z_UUID", "Z_PLIST"),
    "Z_30ASSETS": ("Z_30ALBUMS", "Z_3ASSETS"),
    "Z_1KEYWORDS": ("Z_1ASSETATTRIBUTES", "Z_47KEYWORDS"),
}


def create_photos_schema(conn: sqlite3.Connection, schema: Schema = PHOTOS_SCHEMA) -> None:
    """Create every table of `schema`; `Z_PK` becomes the integer primary key."""
    for table, columns in schema.items():
        body = ", ".join(f"{c} INTEGER PRIMARY KEY" if c == "Z_PK" else c for c in columns)
        conn.execute(f"CREATE TABLE {table} ({body})")
