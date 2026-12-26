"""The `Photos.sqlite` tables and columns a sync depends on, and the check for missing ones.

The contract covers what the Photos snapshot, asset selection and file lookup need. osxphotos
reads many more columns (faces, quality scores) that `cas` never uses; requiring those would
stop working setups for no benefit. Left out on purpose because some supported macOS releases
lack them: `ZASSET.ZADJUSTMENTSSTATE`, `ZINTERNALRESOURCE.ZCOMPACTUTI` and the Shared Library
scope columns.
"""

from __future__ import annotations

import plistlib
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass

# Core Data entity number, which Apple may change in any release.
_NUMBER = "<n>"
_NUMBER_RE = "([0-9]+)"

REQUIRED_COLUMNS: Mapping[str, Mapping[str, str]] = {
    "ZASSET": {
        "Z_PK": "joins an asset to its attributes, resources and albums",
        "ZUUID": "asset identity in the snapshot, skip list and ledger",
        "ZDATECREATED": "capture date in the snapshot",
        "ZMODIFICATIONDATE": "detects changed assets",
        "ZADJUSTMENTTIMESTAMP": "detects edited assets",
        "ZFAVORITE": "favorite flag in the snapshot",
        "ZHIDDEN": "hidden flag used in asset selection",
        "ZTRASHEDSTATE": "leaves out assets in Recently Deleted",
        "ZVISIBILITYSTATE": "tells visible assets from unselected burst frames",
        "ZAVALANCHEUUID": "groups the frames of a burst",
        "ZAVALANCHEPICKTYPE": "tells selected from unselected burst frames",
        "ZKIND": "tells photos from videos",
        "ZKINDSUBTYPE": "recognizes Live Photos and other subtypes",
        "ZDIRECTORY": "folder of the original file",
        "ZFILENAME": "name of the original file inside the library",
    },
    "ZADDITIONALASSETATTRIBUTES": {
        "Z_PK": "joins attributes to keywords",
        "ZASSET": "joins attributes to their asset",
        "ZORIGINALFILENAME": "file name used for the export",
        "ZTIMEZONEOFFSET": "time zone of the capture date",
    },
    "ZGENERICALBUM": {
        "Z_PK": "joins an album to its assets and folder",
        "ZUUID": "album identity",
        "ZTITLE": "album name in the snapshot",
        "ZKIND": "tells albums from folders and system collections",
        "ZTRASHEDSTATE": "leaves out deleted albums",
        "ZPARENTFOLDER": "builds the folder path of an album",
    },
    "ZKEYWORD": {
        "Z_PK": "joins a keyword to its assets",
        "ZTITLE": "keyword text in the snapshot",
    },
    "ZINTERNALRESOURCE": {
        "Z_PK": "resource identity",
        "ZASSET": "joins a resource to its asset",
        "ZRESOURCETYPE": "tells originals from other resources",
        "ZDATASTORESUBTYPE": "tells original from derived files",
        "ZLOCALAVAILABILITY": "shows whether the file is on this Mac or only in iCloud",
    },
    "Z_METADATA": {
        "Z_VERSION": "Core Data store version",
        "Z_UUID": "library identity for the NAS marker",
        "Z_PLIST": "holds the Photos model version",
    },
}


@dataclass(frozen=True, slots=True)
class JoinTable:
    """A join table and its columns, where `<n>` stands for a number that differs by release.

    When the table name contains `<n>`, its columns must carry the same number. Otherwise `<n>`
    in a column matches any number.
    """

    table: str
    columns: Mapping[str, str]


JOIN_TABLES = (
    JoinTable(
        "Z_<n>ASSETS",
        {
            "Z_<n>ALBUMS": "album side of album membership",
            "Z_3ASSETS": "asset side of album membership",
        },
    ),
    JoinTable(
        "Z_1KEYWORDS",
        {
            "Z_1ASSETATTRIBUTES": "asset side of keyword assignment",
            "Z_<n>KEYWORDS": "keyword side of keyword assignment",
        },
    ),
)


@dataclass(frozen=True, slots=True)
class MissingSchemaItems:
    """Contract items absent from a database: whole tables, and `TABLE.COLUMN` names."""

    tables: tuple[str, ...]
    columns: tuple[str, ...]

    def __bool__(self) -> bool:
        return bool(self.tables or self.columns)


def _match(template: str, name: str) -> re.Match[str] | None:
    return re.fullmatch(re.escape(template).replace(re.escape(_NUMBER), _NUMBER_RE), name)


def _missing_columns(
    conn: sqlite3.Connection, table: str, templates: Mapping[str, str]
) -> list[str]:
    rows = conn.execute("SELECT name FROM pragma_table_info(?)", (table,)).fetchall()
    present = [str(row[0]) for row in rows]
    return [
        f"{table}.{template}"
        for template in templates
        if not any(_match(template, name) for name in present)
    ]


def _missing_join_columns(
    conn: sqlite3.Connection, join: JoinTable, tables: set[str]
) -> list[str] | None:
    """Return the missing columns of the best matching table, or None if no table matches."""
    results: list[list[str]] = []
    for table in sorted(tables):
        match = _match(join.table, table)
        if match is None:
            continue
        columns = join.columns
        if match.groups():
            columns = {c.replace(_NUMBER, match[1]): why for c, why in columns.items()}
        results.append(_missing_columns(conn, table, columns))
    return min(results, key=len, default=None)


def find_missing_schema_items(conn: sqlite3.Connection) -> MissingSchemaItems:
    """Compare an open `Photos.sqlite` with the contract; extra tables and columns are ignored.

    Only contract tables are introspected: reading every table fails on macOS 27, where one
    uses a tokenizer that is private to Apple. SQLite errors propagate, so an unreadable
    database is never reported as a changed schema.
    """
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    tables = {str(row[0]) for row in rows}
    missing_tables = sorted(REQUIRED_COLUMNS.keys() - tables)
    missing_columns: list[str] = []
    for table, columns in REQUIRED_COLUMNS.items():
        if table in tables:
            missing_columns += _missing_columns(conn, table, columns)
    for join in JOIN_TABLES:
        missing = _missing_join_columns(conn, join, tables)
        if missing is None:
            missing_tables.append(join.table)
        else:
            missing_columns += missing
    return MissingSchemaItems(tuple(missing_tables), tuple(missing_columns))


def parse_photos_model_version(blob: object) -> int | None:
    """Return `PLModelVersion` from a `Z_PLIST` value, or None if absent or unreadable."""
    if not isinstance(blob, bytes):
        return None
    try:
        data = plistlib.loads(blob)
    except Exception:  # plistlib raises many unrelated types on malformed input.
        return None
    version = data.get("PLModelVersion") if isinstance(data, dict) else None
    return version if isinstance(version, int) and not isinstance(version, bool) else None


def read_photos_model_version(conn: sqlite3.Connection) -> int | None:
    """Return `PLModelVersion` from `Z_METADATA.Z_PLIST`, or None if absent or unreadable.

    The number is only for display. Never compare it: macOS 27 went from five digits to nine.
    """
    try:
        row = conn.execute("SELECT Z_PLIST FROM Z_METADATA LIMIT 1").fetchone()
    except sqlite3.Error:
        return None
    return parse_photos_model_version(row[0]) if row is not None else None
