"""The canary against the real `Photos.sqlite` layout of each supported macOS release.

Every file in `tests/fixtures/photos_schemas/` is picked up on its own, so a new release needs
a new fixture and no change here.
"""

from __future__ import annotations

import io
import json
import re
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cloudalbumsync.canary import (
    _open_wal_copy,
    _require_schema_contract,
    verify_photos_library_schema,
)
from cloudalbumsync.exceptions import CanaryFailedError
from cloudalbumsync.photos_contract import JOIN_TABLES, REQUIRED_COLUMNS, find_missing_schema_items
from cloudalbumsync.schema_fingerprint import (
    SchemaManifest,
    build_schema_manifest,
    layout_digest,
    serialize_manifest,
)
from scripts.photos_schema_fixture import FIXTURE_DIR, main, parse_fingerprint
from tests.macos27_photos_db import CORE_DATA_FTS_TABLE
from tests.photos_schema_corpus import (
    FIXTURE_PATHS,
    MADE_UP_LIBRARY_UUID,
    Tables,
    build_library,
    create_tables,
    load_fixture,
)

SCOPE_COLUMNS = {
    "ZACTIVELIBRARYSCOPEPARTICIPATIONSTATE",
    "ZLIBRARYSCOPESHARESTATE",
    "ZLIBRARYSCOPE",
}
# macOS 15.4.1, 15.7.2, 26.0 beta, 26.1, 27.0 beta and 27.2.
SEED_MODEL_VERSIONS = {18508, 18600, 19063, 19320, 270009700, 270200900}
CORPUS = {path.stem: load_fixture(path) for path in FIXTURE_PATHS}
every_fixture = pytest.mark.parametrize("path", FIXTURE_PATHS, ids=lambda path: path.stem)


def _contract_tables(tables: Tables) -> dict[str, tuple[str, dict[str, str]]]:
    """Map each contract table in `tables` to its name and columns as the canary reports them.

    The columns map the real column name to the reported one, which keeps `<n>` where the
    contract accepts any number.
    """
    found = {t: (t, {c: c for c in columns}) for t, columns in REQUIRED_COLUMNS.items()}
    for join in JOIN_TABLES:
        pattern = join.table.replace("<n>", "([0-9]+)")
        [match] = [m for m in (re.fullmatch(pattern, table) for table in tables) if m]
        columns = {}
        for template in join.columns:
            number = match[1] if match.groups() else "[0-9]+"
            column_pattern = template.replace("<n>", number)
            [real] = [c for c in tables[match[0]] if re.fullmatch(column_pattern, c)]
            columns[real] = real if match.groups() else template
        found[match[0]] = (join.table, columns)
    return found


CONTRACT = {stem: _contract_tables(manifest["tables"]) for stem, manifest in CORPUS.items()}
EVERY_CONTRACT_COLUMN = [
    pytest.param(stem, table, column, f"{table}.{reported}", id=f"{stem}-{table}.{column}")
    for stem, contract in CONTRACT.items()
    for table, (_, columns) in contract.items()
    for column, reported in columns.items()
]
EVERY_CONTRACT_TABLE = [
    pytest.param(stem, table, reported, id=f"{stem}-{table}")
    for stem, contract in CONTRACT.items()
    for table, (reported, _) in contract.items()
]


def _drift_message(tables: Tables) -> str:
    """Return the canary's message for an in-memory database with these tables."""
    with closing(sqlite3.connect(":memory:")) as conn:
        create_tables(conn, tables)
        with pytest.raises(CanaryFailedError) as excinfo:
            _require_schema_contract(conn)
    return str(excinfo.value)


def test_corpus_covers_the_supported_releases() -> None:
    versions = {manifest["photos_model_version"] for manifest in CORPUS.values()}
    assert versions >= SEED_MODEL_VERSIONS


@every_fixture
def test_canary_passes_on_a_real_layout(tmp_path: Path, path: Path) -> None:
    root = tmp_path.resolve()
    manifest = load_fixture(path)
    db_file = build_library(root / "Lib.photoslibrary", manifest)
    info = verify_photos_library_schema(root / "Lib.photoslibrary")
    assert (info["library_uuid"], info["asset_count"]) == (MADE_UP_LIBRARY_UUID, 0)

    with _open_wal_copy(db_file, scratch_root=root) as conn:
        assert not find_missing_schema_items(conn)
        rebuilt = build_schema_manifest(conn)
    assert rebuilt["tables"] == manifest["tables"]
    assert rebuilt["photos_model_version"] == manifest["photos_model_version"]
    assert rebuilt["user_version"] == manifest["user_version"]
    has_full_text = any("FTS" in name for name in manifest["virtual_tables"])
    assert rebuilt["virtual_tables"] == ([CORE_DATA_FTS_TABLE] if has_full_text else [])


def test_macos27_layouts_have_a_full_text_table() -> None:
    for version in ("270009700", "270200900"):
        assert any("FTS" in name for name in CORPUS[version]["virtual_tables"])


def _without(columns: dict[str, str], column: str) -> dict[str, str]:
    return {name: declared for name, declared in columns.items() if name != column}


def _renamed(columns: dict[str, str], column: str) -> dict[str, str]:
    return {**_without(columns, column), f"{column}RENAMED": columns[column]}


@pytest.mark.parametrize("drift", [_without, _renamed], ids=["dropped", "renamed"])
@pytest.mark.parametrize(("stem", "table", "column", "reported"), EVERY_CONTRACT_COLUMN)
def test_drifted_contract_column_is_named(
    stem: str,
    table: str,
    column: str,
    reported: str,
    drift: Callable[[dict[str, str], str], dict[str, str]],
) -> None:
    tables = CORPUS[stem]["tables"]
    message = _drift_message({**tables, table: drift(tables[table], column)})
    assert f"schema missing required columns: {reported}. " in message


@pytest.mark.parametrize(("stem", "table", "reported"), EVERY_CONTRACT_TABLE)
def test_dropped_contract_table_is_named(stem: str, table: str, reported: str) -> None:
    tables = {name: cols for name, cols in CORPUS[stem]["tables"].items() if name != table}
    assert f"schema missing required tables: {reported}. " in _drift_message(tables)


@every_fixture
def test_shared_library_scope_columns_are_present(path: Path) -> None:
    assert load_fixture(path)["tables"]["ZASSET"].keys() >= SCOPE_COLUMNS


@every_fixture
def test_fixture_is_unedited_command_output(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    manifest = json.loads(text)
    assert manifest["digest"] == layout_digest(manifest)
    assert path.stem == str(manifest["photos_model_version"])
    assert text == serialize_manifest(manifest) + "\n"


def test_folder_holds_only_fixtures_and_a_readme() -> None:
    entries = list(FIXTURE_DIR.iterdir())
    assert all(entry.is_file() and not entry.is_symlink() for entry in entries)
    others = {e.name for e in entries if not re.fullmatch(r"[0-9]+\.json", e.name)}
    assert others == {"README.md"}


def test_readme_records_the_source_of_every_fixture() -> None:
    readme = (FIXTURE_DIR / "README.md").read_text(encoding="utf-8")
    for path in FIXTURE_PATHS:
        assert f"`{path.name}`" in readme
    assert "14a3962236571c999375d0440fc865d61e79cc48" in readme
    assert "Permission is hereby granted, free of charge" in readme


class TestConversionScript:
    """`scripts/photos_schema_fixture.py`, which writes the fixtures."""

    @staticmethod
    def _fingerprint(**changes: Any) -> dict[str, Any]:
        """Return a small valid fingerprint with `changes` applied before the digest."""
        manifest: dict[str, Any] = {
            "format_version": 1,
            "macos_build": "26A100",
            "macos_version": "27.0",
            "photos_model_version": 270300000,
            "tables": {"ZASSET": {"ZUUID": "VARCHAR(255)", "Z_PK": "INTEGER", "data": ""}},
            "user_version": 0,
            "virtual_tables": ["Z_SEARCH"],
            **changes,
        }
        manifest["digest"] = layout_digest(manifest)  # type: ignore[arg-type]
        return manifest

    @staticmethod
    def _run(out: Path, source: Path | str, *extra: str) -> int:
        return main([str(source), "--output-dir", str(out), *extra])

    def test_pasted_fingerprint_becomes_a_fixture(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Indented and reordered, as a web page or an editor may leave it.
        pasted = json.dumps(dict(reversed(self._fingerprint().items())), indent=4)
        monkeypatch.setattr("sys.stdin", io.StringIO(f"\n{pasted}\n\n"))
        assert self._run(tmp_path, "-") == 0
        [written] = tmp_path.iterdir()
        assert written.name == "270300000.json"
        expected: SchemaManifest = parse_fingerprint(json.dumps(self._fingerprint()))
        assert written.read_text(encoding="utf-8") == serialize_manifest(expected) + "\n"

    @every_fixture
    def test_database_becomes_the_fixture_it_was_built_from(
        self, tmp_path: Path, path: Path
    ) -> None:
        root = tmp_path.resolve()
        manifest = load_fixture(path)
        db_file = build_library(root / "Lib.photoslibrary", manifest)
        out = root / "out"
        out.mkdir()
        # The last table exists only in `-wal`, so a copy of the main file alone would miss it.
        with closing(sqlite3.connect(db_file)) as writer:
            writer.execute("PRAGMA wal_autocheckpoint = 0")
            writer.execute("CREATE TABLE ZONLYINWAL (Z_PK INTEGER)")
            writer.commit()
            before = db_file.read_bytes()
            assert self._run(out, db_file) == 0
            assert db_file.read_bytes() == before
        written = load_fixture(out / path.name)
        assert written["tables"] == {**manifest["tables"], "ZONLYINWAL": {"Z_PK": "INTEGER"}}
        assert (written["macos_version"], written["macos_build"]) == (None, None)
        assert MADE_UP_LIBRARY_UUID not in (out / path.name).read_text(encoding="utf-8")

    def test_existing_fixture_is_kept_unless_forced(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = tmp_path / "pasted.txt"
        source.write_text(json.dumps(self._fingerprint()), encoding="utf-8")
        out = tmp_path / "out"
        out.mkdir()
        existing = out / "270300000.json"
        existing.write_text("reviewed", encoding="utf-8")
        assert self._run(out, source) == 1
        assert "--force" in capsys.readouterr().err
        assert existing.read_text(encoding="utf-8") == "reviewed"
        assert self._run(out, source, "--force") == 0
        assert load_fixture(existing)["photos_model_version"] == 270300000

    @pytest.mark.parametrize(
        ("changes", "reason"),
        [
            ({"library_name": "Family"}, "unknown keys"),
            ({"format_version": 2}, "format_version"),
            ({"format_version": True}, "format_version"),
            ({"photos_model_version": None}, "photos_model_version"),
            ({"photos_model_version": -1}, "photos_model_version"),
            ({"photos_model_version": "../19320"}, "photos_model_version"),
            ({"user_version": 1.5}, "user_version"),
            ({"macos_version": "my Mac"}, "macos_version"),
            ({"macos_build": "26A100\n"}, "macos_build"),
            ({"tables": []}, "tables"),
            ({"tables": {}}, "tables"),
            ({"tables": {"ACHANGE": {}}}, "table name"),
            ({"tables": {'ZA" (x); --': {}}}, "table name"),
            ({"tables": {"ZASSET\n": {}}}, "table name"),
            ({"tables": {"ZASSET": ["Z_PK"]}}, "columns"),
            ({"tables": {"ZASSET": {"holiday photo.jpg": "VARCHAR"}}}, "column name"),
            ({"tables": {"ZASSET": {"Zé": "VARCHAR"}}}, "column name"),
            ({"tables": {"ZASSET": {"Z_PK": "INTEGER DEFAULT 'x'"}}}, "declared type"),
            ({"tables": {"ZASSET": {"Z_PK": 5}}}, "declared type"),
            ({"virtual_tables": "Z_SEARCH"}, "virtual_tables"),
            ({"virtual_tables": [5]}, "virtual table name"),
            ({"virtual_tables": ["Z SEARCH"]}, "virtual table name"),
            ({"virtual_tables": ["ZB", "ZA"]}, "sorted"),
            ({"virtual_tables": ["ZASSET"]}, "also in tables"),
        ],
    )
    def test_invalid_fingerprint_is_rejected(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        changes: dict[str, Any],
        reason: str,
    ) -> None:
        self._assert_rejected(
            tmp_path, capsys, json.dumps(self._fingerprint(**changes)).encode(), reason
        )

    def test_altered_or_malformed_text_is_rejected(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        valid = self._fingerprint()
        text = json.dumps(valid)
        no_digest = {k: v for k, v in valid.items() if k != "digest"}
        for number, (content, reason) in enumerate(
            [
                (text.replace("ZUUID", "ZUUIDS"), "digest"),
                (json.dumps({**valid, "digest": None}), "digest"),
                (json.dumps(no_digest), "missing keys: digest"),
                (text.replace('"Z_PK"', '"ZUUID": "BLOB", "Z_PK"'), "duplicate key"),
                ("[]", "JSON object"),
                ("not JSON", "not valid JSON"),
                ("[" * 200_000, "not valid JSON"),
                ("\udcff", "utf-8"),
            ]
        ):
            folder = tmp_path / str(number)
            folder.mkdir()
            self._assert_rejected(
                folder, capsys, content.encode("utf-8", "surrogateescape"), reason
            )

    def _assert_rejected(
        self, folder: Path, capsys: pytest.CaptureFixture[str], content: bytes, reason: str
    ) -> None:
        source = folder / "pasted.json"
        source.write_bytes(content)
        out = folder / "out"
        out.mkdir()
        assert self._run(out, source) == 1
        stdout, stderr = capsys.readouterr()
        assert stdout == ""
        assert stderr.startswith("ERROR: ")
        assert reason in stderr
        assert list(out.iterdir()) == []

    def test_database_with_an_unsafe_name_is_rejected(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = tmp_path.resolve()
        db_file = build_library(root / "Lib.photoslibrary", CORPUS["19320"])
        with closing(sqlite3.connect(db_file)) as conn:
            conn.execute('ALTER TABLE ZASSET ADD COLUMN "my cat.jpg" VARCHAR')
            conn.commit()
        out = root / "out"
        out.mkdir()
        assert self._run(out, db_file) == 1
        assert "column name" in capsys.readouterr().err
        assert list(out.iterdir()) == []

    def test_missing_or_damaged_source_fails_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert self._run(tmp_path, tmp_path / "absent.sqlite") == 1
        damaged = tmp_path.resolve() / "Photos.sqlite"
        damaged.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4096)
        with patch("cloudalbumsync.canary.time.sleep"):
            assert self._run(tmp_path, damaged) == 1
        assert capsys.readouterr().err.count("ERROR: ") == 2
