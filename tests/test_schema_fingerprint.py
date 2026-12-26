"""`cas doctor --schema-fingerprint` must describe the schema and reveal nothing else."""

from __future__ import annotations

import json
import plistlib
import sqlite3
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import cloudalbumsync
from cloudalbumsync import schema_fingerprint as sf
from cloudalbumsync.canary import verify_photos_library_schema
from cloudalbumsync.cli import main
from cloudalbumsync.exceptions import CanaryFailedError, TCCPermissionError, UnsafePathError
from tests.macos27_photos_db import CORE_DATA_FTS_TABLE, add_core_data_fts_table
from tests.test_coverage_paths import _make_cfg, _write_cfg_yaml

MARK = "PLANTEDMARKER"
MODEL_VERSION = 16320
GITHUB_POST_BUDGET = 60_000
TOP_LEVEL_KEYS = [
    "digest",
    "format_version",
    "macos_build",
    "macos_version",
    "photos_model_version",
    "tables",
    "user_version",
    "virtual_tables",
]
DDL = (
    f"CREATE TABLE ZASSET (Z_PK INTEGER PRIMARY KEY, ZUUID VARCHAR DEFAULT '{MARK}-default', "
    "ZDIRECTORY VARCHAR, ZFILENAME VARCHAR, ZDATECREATED TIMESTAMP, ZUNTYPED)",
    "CREATE TABLE ZGENERICALBUM (Z_PK INTEGER PRIMARY KEY, ZTITLE VARCHAR, ZUUID VARCHAR)",
    "CREATE TABLE Z_METADATA (Z_VERSION INTEGER PRIMARY KEY, Z_UUID VARCHAR(255), Z_PLIST BLOB)",
    "CREATE TABLE ACHANGE (Z_PK INTEGER PRIMARY KEY)",
    "CREATE INDEX ZASSET_ZUUID_INDEX ON ZASSET (ZUUID)",
)


@pytest.fixture(autouse=True)
def _macos_host() -> Iterator[None]:
    """Pin the host version so results do not depend on the machine running the tests."""
    with patch.object(sf, "read_macos_version", return_value=("27.0", "26A100")):
        yield


def _plist(version: object) -> bytes:
    return plistlib.dumps(
        {"PLModelVersion": version, "NSStoreModelVersionIdentifiers": [f"{MARK}-plist"]},
        fmt=plistlib.FMT_BINARY,
    )


def _db(lib: Path) -> Path:
    return lib / "database" / "Photos.sqlite"


def _execute(lib: Path, *statements: str) -> None:
    conn = sqlite3.connect(_db(lib))
    try:
        for statement in statements:
            conn.execute(statement)
        conn.commit()
    finally:
        conn.close()


def _make_library(lib: Path, *, rows: int = 0, plist: object = None) -> Path:
    _db(lib).parent.mkdir(parents=True)
    _execute(lib, *DDL)
    conn = sqlite3.connect(_db(lib))
    try:
        conn.execute(
            "INSERT INTO Z_METADATA VALUES (1, ?, ?)",
            (f"{MARK}-library-uuid", _plist(MODEL_VERSION) if plist is None else plist),
        )
        conn.executemany(
            "INSERT INTO ZASSET (ZUUID, ZDIRECTORY, ZFILENAME) VALUES (?, ?, ?)",
            ((f"{MARK}-{i}", f"{MARK}/dir", f"{MARK}-{i}.heic") for i in range(rows)),
        )
        conn.executemany(
            "INSERT INTO ZGENERICALBUM (ZTITLE, ZUUID) VALUES (?, ?)",
            ((f"{MARK} album {i}", f"{MARK}-album-{i}") for i in range(rows)),
        )
        conn.commit()
    finally:
        conn.close()
    return lib


def _config(tmp_path: Path) -> tuple[Path, Path]:
    """Return a config file and the (not yet created) library folder it names."""
    cfg = _make_cfg(tmp_path / f"{MARK} Family")
    return _write_cfg_yaml(cfg, tmp_path / "config.yaml"), cfg.photos.library_path


def _run(config: Path, *extra: str) -> int:
    return main(["--config", str(config), "doctor", "--schema-fingerprint", *extra])


def _build(lib: Path, **host: str | None) -> dict[str, Any]:
    conn = sqlite3.connect(_db(lib))
    try:
        return dict(sf.build_schema_manifest(conn, **host))
    finally:
        conn.close()


def test_prints_one_sorted_json_document(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, lib = _config(tmp_path)
    _make_library(lib)
    assert _run(config) == 0
    out, err = capsys.readouterr()
    assert err == ""
    report = json.loads(out)
    assert list(report) == TOP_LEVEL_KEYS
    assert report["format_version"] == sf.FORMAT_VERSION
    assert (report["macos_version"], report["macos_build"]) == ("27.0", "26A100")
    assert report["photos_model_version"] == MODEL_VERSION
    assert report["user_version"] == 0
    assert report["virtual_tables"] == []
    assert list(report["tables"]) == ["ZASSET", "ZGENERICALBUM", "Z_METADATA"]
    assert list(report["tables"]["ZASSET"].items()) == [
        ("ZDATECREATED", "TIMESTAMP"),
        ("ZDIRECTORY", "VARCHAR"),
        ("ZFILENAME", "VARCHAR"),
        ("ZUNTYPED", ""),
        ("ZUUID", "VARCHAR"),
        ("Z_PK", "INTEGER"),
    ]
    assert len(report["digest"]) == 64
    assert sum(line.startswith('"Z') for line in out.splitlines()) == len(report["tables"])


def test_output_does_not_depend_on_rows_and_reveals_no_content(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    outputs = []
    for name, rows in (("empty", 0), ("full", 10_000)):
        config, lib = _config(tmp_path / name)
        _make_library(lib, rows=rows)
        for _ in range(2):
            assert _run(config) == 0
            out, err = capsys.readouterr()
            assert MARK not in out + err
            assert str(tmp_path) not in out + err
            outputs.append(out)
    assert len(set(outputs)) == 1
    assert "10000" not in outputs[0]


def test_digest_covers_layout_and_versions_but_not_macos(tmp_path: Path) -> None:
    lib = _make_library(tmp_path / "Lib.photoslibrary")
    first = _build(lib, macos_version="15.0", macos_build="24A1")
    other_mac = _build(lib, macos_version="27.2", macos_build="26C2")
    assert first["macos_version"] != other_mac["macos_version"]
    digests = [first["digest"]]
    assert other_mac["digest"] == digests[0]
    for change in (
        "PRAGMA user_version = 7",
        "ALTER TABLE ZASSET ADD COLUMN ZNEW INTEGER",
        "ALTER TABLE ZASSET RENAME COLUMN ZNEW TO ZNEWER",
        "CREATE TABLE ZADDED (Z_PK INTEGER)",
        "UPDATE Z_METADATA SET Z_PLIST = NULL",
    ):
        _execute(lib, change)
        digests.append(_build(lib)["digest"])
    assert len(set(digests)) == len(digests)


def test_digest_ignores_indexes_and_column_order(tmp_path: Path) -> None:
    lib = _make_library(tmp_path / "Lib.photoslibrary")
    before = _build(lib)
    _execute(
        lib,
        "DROP INDEX ZASSET_ZUUID_INDEX",
        "DROP TABLE ZGENERICALBUM",
        "CREATE TABLE ZGENERICALBUM (ZUUID VARCHAR, ZTITLE VARCHAR, Z_PK INTEGER PRIMARY KEY)",
    )
    assert _build(lib) == before


def test_macos27_virtual_table_is_listed_by_name_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, lib = _config(tmp_path)
    _make_library(lib)
    add_core_data_fts_table(_db(lib))
    assert _run(config) == 0
    out, _ = capsys.readouterr()
    report = json.loads(out)
    assert report["virtual_tables"] == [CORE_DATA_FTS_TABLE]
    assert CORE_DATA_FTS_TABLE not in report["tables"]
    assert "_CoreDataTokenizer" not in out


def test_large_layout_fits_in_one_github_post() -> None:
    # 100 tables and 1,520 columns, with names about as long as those in a real library.
    types = ("INTEGER", "VARCHAR", "TIMESTAMP", "FLOAT", "BLOB")
    counts = [16] * 20 + [15] * 80
    conn = sqlite3.connect(":memory:")
    try:
        for t, count in enumerate(counts):
            columns = ", ".join(
                f"ZSAMPLECOLUMNNAME{c:03d} {types[c % len(types)]}" for c in range(count)
            )
            conn.execute(f"CREATE TABLE ZSAMPLETABLENAME{t:03d} ({columns})")
        manifest = sf.build_schema_manifest(conn, macos_version="27.0", macos_build="26A100")
    finally:
        conn.close()
    assert len(manifest["tables"]) == 100
    assert sum(len(columns) for columns in manifest["tables"].values()) == 1520
    assert len(sf.serialize_manifest(manifest)) < GITHUB_POST_BUDGET


@pytest.mark.parametrize(
    "plist",
    [b"not a plist", f"{MARK}-text", 5, _plist(f"{MARK}-version"), _plist(True)],
    ids=["garbage", "text", "integer", "string-version", "bool-version"],
)
def test_unreadable_model_version_is_null(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], plist: object
) -> None:
    config, lib = _config(tmp_path)
    _make_library(lib, plist=plist)
    assert _run(config) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["photos_model_version"] is None
    assert MARK not in out + err


def test_model_version_comes_from_the_highest_store_version(tmp_path: Path) -> None:
    lib = _make_library(tmp_path / "Lib.photoslibrary")
    conn = sqlite3.connect(_db(lib))
    try:
        conn.execute("INSERT INTO Z_METADATA VALUES (2, 'x', ?)", (_plist(270_000_001),))
        conn.commit()
    finally:
        conn.close()
    assert _build(lib)["photos_model_version"] == 270_000_001


@pytest.mark.parametrize(
    "drift",
    ["DROP TABLE Z_METADATA", "ALTER TABLE ZASSET RENAME TO ZRENAMEDASSET"],
)
def test_works_when_the_schema_fails_the_canary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], drift: str
) -> None:
    config, lib = _config(tmp_path)
    _make_library(lib)
    _execute(lib, drift)
    with pytest.raises(CanaryFailedError):
        verify_photos_library_schema(lib)
    assert _run(config) == 0
    assert json.loads(capsys.readouterr().out)["tables"]


def _assert_private_failure(config: Path, tmp_path: Path, capsys: Any) -> str:
    assert _run(config) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith("ERROR: ")
    for private in (MARK, "photoslibrary", str(tmp_path), "Traceback"):
        assert private not in err
    return str(err)


@pytest.mark.parametrize("content", [None, b"damaged " * 1000], ids=["missing", "damaged"])
def test_unusable_database_fails_without_naming_the_library(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: bytes | None
) -> None:
    config, lib = _config(tmp_path)
    if content is not None:
        _db(lib).parent.mkdir(parents=True)
        _db(lib).write_bytes(content)
    assert "could not be read" in _assert_private_failure(config, tmp_path, capsys)


@pytest.mark.parametrize("error", [TCCPermissionError, PermissionError])
def test_denied_access_names_full_disk_access_but_no_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], error: type[Exception]
) -> None:
    config, lib = _config(tmp_path)
    with patch.object(sf, "open_photos_sqlite_readonly", side_effect=error(f"denied: {lib}")):
        err = _assert_private_failure(config, tmp_path, capsys)
    assert "Full Disk Access" in err


@pytest.mark.parametrize("body", [None, f"state_dir: [{MARK}", f"photos: {{library_path: {MARK}}}"])
def test_config_error_does_not_quote_the_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], body: str | None
) -> None:
    config, _ = _config(tmp_path)
    if body is None:
        config.unlink()
    else:
        config.write_text(body, encoding="utf-8")
    assert "configuration" in _assert_private_failure(config, tmp_path, capsys)


def _files(root: Path) -> set[Path]:
    return set(root.rglob("*"))


def test_runs_no_other_check_and_writes_no_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, lib = _config(tmp_path)
    _make_library(lib)
    before = _files(tmp_path)
    with (
        patch("cloudalbumsync.cli.check_identity") as identity,
        patch("cloudalbumsync.cli.run_doctor") as doctor,
        patch("socket.socket", side_effect=AssertionError("network")),
        patch("subprocess.Popen", side_effect=AssertionError("subprocess")),
    ):
        assert _run(config, "--probe-remote", "--json", "--redact") == 0
    identity.assert_not_called()
    doctor.assert_not_called()
    assert _files(tmp_path) == before
    assert json.loads(capsys.readouterr().out)["format_version"] == sf.FORMAT_VERSION


def _package_files_containing(text: str) -> set[str]:
    package = Path(cloudalbumsync.__file__).parent
    return {
        path.name
        for path in package.rglob("*")
        if path.is_file()
        and path.suffix != ".pyc"
        and path.name != "schema_fingerprint.py"
        and text in path.read_text(encoding="utf-8")
    }


def test_only_the_cli_runs_the_fingerprint() -> None:
    assert _package_files_containing("schema_fingerprint") == {"cli.py"}
    # The canary only names the command in its error message.
    assert _package_files_containing("schema-fingerprint") == {"cli.py", "canary.py"}


class TestMacosVersion:
    """`read_macos_version`, imported directly because the autouse fixture patches it."""

    @staticmethod
    def _read(platform: str, version: str, outcome: Any) -> tuple[str | None, str | None]:
        with (
            patch("sys.platform", platform),
            patch("platform.mac_ver", return_value=(version, ("", "", ""), "")),
            patch.object(sf, "resolve_trusted_binary", return_value="/usr/bin/sw_vers"),
            patch("subprocess.run", side_effect=[outcome]) as run,
        ):
            result = _REAL_READ_MACOS_VERSION()
        if platform == "darwin":
            assert run.call_args.args[0] == ["/usr/bin/sw_vers", "-buildVersion"]
            assert run.call_args.kwargs["shell"] is False
            assert run.call_args.kwargs["timeout"] > 0
        else:
            run.assert_not_called()
        return result

    @staticmethod
    def _done(stdout: str, code: int = 0) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], code, stdout, "")

    def test_reads_version_and_build(self) -> None:
        assert self._read("darwin", "27.0.1", self._done("26A5279m\n")) == ("27.0.1", "26A5279m")

    def test_is_null_off_macos(self) -> None:
        assert self._read("linux", "", self._done("")) == (None, None)

    @pytest.mark.parametrize(
        "outcome",
        [
            subprocess.CompletedProcess([], 1, "26A100", ""),
            subprocess.CompletedProcess([], 0, f"{MARK} text", ""),
            subprocess.TimeoutExpired("sw_vers", 1),
            OSError("no such file"),
            UnsafePathError("untrusted"),
        ],
    )
    def test_unreadable_values_are_null(self, outcome: Any) -> None:
        assert self._read("darwin", "", outcome) == (None, None)


_REAL_READ_MACOS_VERSION = sf.read_macos_version
