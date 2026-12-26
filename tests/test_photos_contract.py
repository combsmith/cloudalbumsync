"""The canary must stop on a missing Photos.sqlite column, and only on a missing one."""

from __future__ import annotations

import plistlib
import sqlite3
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest

from cloudalbumsync.canary import verify_photos_library_schema
from cloudalbumsync.cli import main
from cloudalbumsync.exceptions import CanaryFailedError
from cloudalbumsync.health import run_doctor
from cloudalbumsync.photos_contract import (
    JOIN_TABLES,
    REQUIRED_COLUMNS,
    find_missing_schema_items,
    read_photos_model_version,
)
from tests.macos27_photos_db import add_core_data_fts_table
from tests.photos_schema import PHOTOS_SCHEMA, Schema, create_photos_schema
from tests.test_coverage_paths import _make_cfg, _write_cfg_yaml

Drift = Callable[[str, str], Schema]

LIB_UUID = "11111111-2222-3333-4444-555555555555"
EVERY_COLUMN = [(table, column) for table, columns in PHOTOS_SCHEMA.items() for column in columns]
# A drifted join column is reported with its number, or as `<n>` when the number is free.
REPORTED_AS = {"Z_1KEYWORDS.Z_47KEYWORDS": "Z_1KEYWORDS.Z_<n>KEYWORDS"}


def _plist(version: object) -> bytes:
    return plistlib.dumps({"PLModelVersion": version}, fmt=plistlib.FMT_BINARY)


def _make_library(
    lib: Path,
    schema: Schema = PHOTOS_SCHEMA,
    *,
    plist: object = None,
    library_uuid: str = LIB_UUID,
) -> Path:
    db_file = lib / "database" / "Photos.sqlite"
    db_file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_file)
    try:
        create_photos_schema(conn, schema)
        values = {"Z_UUID": library_uuid, "Z_PLIST": plist}
        present = [name for name in values if name in schema.get("Z_METADATA", ())]
        if present:
            marks = ", ".join("?" for _ in present)
            conn.execute(
                f"INSERT INTO Z_METADATA ({', '.join(present)}) VALUES ({marks})",
                [values[name] for name in present],
            )
        conn.commit()
    finally:
        conn.close()
    return lib


def _without(table: str, column: str) -> dict[str, tuple[str, ...]]:
    return {**PHOTOS_SCHEMA, table: tuple(c for c in PHOTOS_SCHEMA[table] if c != column)}


def _renamed(table: str, column: str) -> dict[str, tuple[str, ...]]:
    columns = tuple(f"{c}RENAMED" if c == column else c for c in PHOTOS_SCHEMA[table])
    return {**PHOTOS_SCHEMA, table: columns}


def _with_joins(album: int, keyword: int) -> dict[str, tuple[str, ...]]:
    schema = {k: v for k, v in PHOTOS_SCHEMA.items() if k != "Z_30ASSETS"}
    schema[f"Z_{album}ASSETS"] = (f"Z_{album}ALBUMS", "Z_3ASSETS")
    schema["Z_1KEYWORDS"] = ("Z_1ASSETATTRIBUTES", f"Z_{keyword}KEYWORDS")
    return schema


def test_contract_and_test_schema_list_the_same_columns() -> None:
    plain = {table: tuple(columns) for table, columns in REQUIRED_COLUMNS.items()}
    joins = {"Z_30ASSETS", "Z_1KEYWORDS"}
    assert plain == {k: v for k, v in PHOTOS_SCHEMA.items() if k not in joins}
    assert [(j.table, tuple(j.columns)) for j in JOIN_TABLES] == [
        ("Z_<n>ASSETS", ("Z_<n>ALBUMS", "Z_3ASSETS")),
        ("Z_1KEYWORDS", ("Z_1ASSETATTRIBUTES", "Z_<n>KEYWORDS")),
    ]
    reasons = [r for columns in REQUIRED_COLUMNS.values() for r in columns.values()]
    reasons += [r for join in JOIN_TABLES for r in join.columns.values()]
    assert all(reason.strip() for reason in reasons)


@pytest.mark.parametrize(("table", "column"), EVERY_COLUMN)
@pytest.mark.parametrize("drift", [_without, _renamed], ids=["dropped", "renamed"])
def test_missing_column_is_named(tmp_path: Path, drift: Drift, table: str, column: str) -> None:
    lib = _make_library(tmp_path / "Lib.photoslibrary", drift(table, column))
    with pytest.raises(CanaryFailedError, match="missing required columns: ") as excinfo:
        verify_photos_library_schema(lib)
    name = f"{table}.{column}"
    listed = str(excinfo.value).split("missing required columns: ")[1].split(" (")[0].split(". ")[0]
    assert listed == REPORTED_AS.get(name, name)


@pytest.mark.parametrize("table", sorted(PHOTOS_SCHEMA))
def test_missing_table_is_named(tmp_path: Path, table: str) -> None:
    schema = {k: v for k, v in PHOTOS_SCHEMA.items() if k != table}
    lib = _make_library(tmp_path / "Lib.photoslibrary", schema)
    reported = "Z_<n>ASSETS" if table == "Z_30ASSETS" else table
    with pytest.raises(CanaryFailedError, match=f"missing required tables: {reported}"):
        verify_photos_library_schema(lib)


def test_every_missing_item_and_the_model_version_are_reported(tmp_path: Path) -> None:
    schema = {k: v for k, v in PHOTOS_SCHEMA.items() if k != "ZKEYWORD"}
    schema["ZASSET"] = tuple(c for c in schema["ZASSET"] if c not in ("ZUUID", "ZHIDDEN"))
    schema["Z_30ASSETS"] = ("Z_30ALBUMS",)
    lib = _make_library(tmp_path / "Lib.photoslibrary", schema, plist=_plist(270200900))
    with pytest.raises(CanaryFailedError) as excinfo:
        verify_photos_library_schema(lib)
    message = str(excinfo.value)
    assert "missing required tables: ZKEYWORD;" in message
    assert (
        "missing required columns: ZASSET.ZUUID, ZASSET.ZHIDDEN, Z_30ASSETS.Z_3ASSETS "
        "(Photos model version 270200900)" in message
    )


def test_drift_message_asks_for_the_schema_fingerprint(tmp_path: Path) -> None:
    lib = _make_library(tmp_path / "Lib.photoslibrary", _without("ZASSET", "ZUUID"))
    with pytest.raises(CanaryFailedError) as excinfo:
        verify_photos_library_schema(lib)
    message = str(excinfo.value)
    assert "run `cas doctor --schema-fingerprint`" in message
    assert "with the same --profile or --config that failed" in message
    assert "and share the result" in message
    assert "https://github.com/combsmith/cloudalbumsync/discussions" in message
    assert str(tmp_path) not in message


def test_extra_tables_and_columns_pass(tmp_path: Path) -> None:
    schema = {table: (*columns, "ZEXTRA") for table, columns in PHOTOS_SCHEMA.items()}
    schema["ZBRANDNEW"] = ("Z_PK",)
    schema["Z_3MEMORIESBEINGCURATEDASSETS"] = ("Z_3CURATEDASSETS",)
    lib = _make_library(tmp_path / "Lib.photoslibrary", schema)
    add_core_data_fts_table(lib / "database" / "Photos.sqlite")
    info = verify_photos_library_schema(lib)
    assert info == {
        "library_uuid": LIB_UUID,
        "asset_count": 0,
        "tables": ["ZADDITIONALASSETATTRIBUTES", "ZASSET", "Z_METADATA"],
    }


@pytest.mark.parametrize(("album", "keyword"), [(26, 36), (30, 47), (33, 52), (34, 53), (123, 456)])
def test_join_table_numbers_may_change(tmp_path: Path, album: int, keyword: int) -> None:
    lib = _make_library(tmp_path / "Lib.photoslibrary", _with_joins(album, keyword))
    assert verify_photos_library_schema(lib)["library_uuid"] == LIB_UUID


@pytest.mark.parametrize("other", ["Z_2ASSETS", "Z_99ASSETS"])
def test_unrelated_table_matching_the_album_pattern(tmp_path: Path, other: str) -> None:
    good = {**PHOTOS_SCHEMA, other: ("Z_3SOMETHING",)}
    lib = _make_library(tmp_path / "Good.photoslibrary", good)
    assert verify_photos_library_schema(lib)["library_uuid"] == LIB_UUID

    drifted = {**good, "Z_30ASSETS": ("Z_30ALBUMS",)}
    lib = _make_library(tmp_path / "Drifted.photoslibrary", drifted)
    with pytest.raises(CanaryFailedError, match=r"columns: Z_30ASSETS\.Z_3ASSETS\b"):
        verify_photos_library_schema(lib)


def test_album_join_column_must_carry_the_table_number(tmp_path: Path) -> None:
    schema = {**PHOTOS_SCHEMA, "Z_30ASSETS": ("Z_31ALBUMS", "Z_3ASSETS")}
    lib = _make_library(tmp_path / "Lib.photoslibrary", schema)
    with pytest.raises(CanaryFailedError, match=r"columns: Z_30ASSETS\.Z_30ALBUMS\b"):
        verify_photos_library_schema(lib)


@pytest.mark.parametrize("version", [1, 19320, 270200900, 10**15])
def test_unknown_model_version_passes(tmp_path: Path, version: int) -> None:
    lib = _make_library(tmp_path / "Lib.photoslibrary", plist=_plist(version))
    assert verify_photos_library_schema(lib)["library_uuid"] == LIB_UUID


def _open(lib: Path) -> sqlite3.Connection:
    return sqlite3.connect(lib / "database" / "Photos.sqlite")


@pytest.mark.parametrize("fmt", [plistlib.FMT_BINARY, plistlib.FMT_XML])
def test_model_version_is_read(tmp_path: Path, fmt: plistlib.PlistFormat) -> None:
    blob = plistlib.dumps({"PLModelVersion": 19320}, fmt=fmt)
    conn = _open(_make_library(tmp_path / "Lib.photoslibrary", plist=blob))
    try:
        assert read_photos_model_version(conn) == 19320
        missing = find_missing_schema_items(conn)
        assert (missing.tables, missing.columns) == ((), ())
        assert not missing
    finally:
        conn.close()


@pytest.mark.parametrize(
    "plist",
    [
        None,
        "text, not a blob",
        b"",
        b"not a property list",
        b"<?xml version='1.0'?><plist><dict>",
        _plist(19320)[:-12],
        plistlib.dumps(["a list"]),
        plistlib.dumps({"Other": 1}),
        _plist("19320"),
        _plist(True),
    ],
)
def test_unreadable_model_version_is_none_and_never_fails(tmp_path: Path, plist: object) -> None:
    lib = _make_library(tmp_path / "Lib.photoslibrary", plist=plist)
    conn = _open(lib)
    try:
        assert read_photos_model_version(conn) is None
    finally:
        conn.close()
    assert verify_photos_library_schema(lib)["library_uuid"] == LIB_UUID


def test_drift_message_omits_an_unreadable_model_version(tmp_path: Path) -> None:
    lib = _make_library(tmp_path / "Lib.photoslibrary", _without("Z_METADATA", "Z_PLIST"))
    with pytest.raises(CanaryFailedError, match=r"Z_METADATA\.Z_PLIST") as excinfo:
        verify_photos_library_schema(lib)
    assert "model version" not in str(excinfo.value)


def test_empty_metadata_and_empty_uuid(tmp_path: Path) -> None:
    lib = _make_library(tmp_path / "Lib.photoslibrary", library_uuid="")
    with pytest.raises(CanaryFailedError, match=r"Z_METADATA\.Z_UUID is empty"):
        verify_photos_library_schema(lib)
    conn = _open(lib)
    try:
        conn.execute("DELETE FROM Z_METADATA")
        assert read_photos_model_version(conn) is None
    finally:
        conn.close()


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("command", ["sync", "export"])
def test_drift_stops_the_run_before_any_work(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str, dry_run: bool
) -> None:
    root = tmp_path.resolve()
    cfg = _make_cfg(root)
    _make_library(cfg.photos.library_path, _renamed("ZASSET", "ZADJUSTMENTTIMESTAMP"))
    cfg_path = _write_cfg_yaml(cfg, root / "config.yaml")
    argv = ["--config", str(cfg_path), command, *(["--dry-run"] if dry_run else [])]
    with (
        patch("cloudalbumsync.cli.check_osxphotos_cli", return_value="0.78.3"),
        patch("cloudalbumsync.cli.send_notification"),
        patch("cloudalbumsync.cli.refresh_photos_snapshot") as snapshot,
        patch("cloudalbumsync.cli.run_spool_export") as export,
        patch("cloudalbumsync.cli.run_transfer") as transfer,
        patch("cloudalbumsync.cli._run_bridge_phase") as bridge,
    ):
        assert main(argv) == 1
    for phase in (snapshot, export, transfer, bridge):
        phase.assert_not_called()
    assert "ZASSET.ZADJUSTMENTTIMESTAMP" in capsys.readouterr().err


def test_doctor_shows_the_missing_column(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path.resolve())
    _make_library(cfg.photos.library_path, _without("ZASSET", "ZUUID"), plist=_plist(19320))
    with patch("cloudalbumsync.health.check_osxphotos_cli", return_value="0.78.3"):
        check = run_doctor(cfg, redact=True)["checks"]["photos_sqlite"]
    assert check.startswith("ERROR: ")
    assert "ZASSET.ZUUID (Photos model version 19320)" in check
    assert "`cas doctor --schema-fingerprint`" in check
