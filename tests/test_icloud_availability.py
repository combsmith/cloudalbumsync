"""`scripts/icloud_availability.py` against synthetic libraries and a stubbed osxphotos."""

from __future__ import annotations

import json
import os
import plistlib
import sqlite3
import subprocess
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from cloudalbumsync.exceptions import TCCPermissionError, UnsafePathError
from scripts import icloud_availability as script
from tests.photos_schema import PHOTOS_SCHEMA, create_photos_schema

SCHEMA = {
    **PHOTOS_SCHEMA,
    "ZASSET": (*PHOTOS_SCHEMA["ZASSET"], "ZSAVEDASSETTYPE", "ZMOMENTSHARE"),
    "ZADDITIONALASSETATTRIBUTES": (
        *PHOTOS_SCHEMA["ZADDITIONALASSETATTRIBUTES"],
        "ZORIGINALFILESIZE",
        "ZSYNDICATIONIDENTIFIER",
        "ZSYNDICATIONHISTORY",
    ),
    "ZINTERNALRESOURCE": (
        *PHOTOS_SCHEMA["ZINTERNALRESOURCE"],
        "ZREMOTEAVAILABILITY",
        "ZDATALENGTH",
    ),
}
MODEL_VERSION = 19320
PRIVATE_NAME = "Private Family Library"
VERSION_TEXT = "osxphotos, version 0.78.3\nPython executable: /private/venv/bin/python\n"
Runner = Callable[..., subprocess.CompletedProcess[str]]


def _uuid(number: int) -> str:
    return f"ABCDEF00-0000-4000-8000-{number:012d}"


class Library:
    """A synthetic library; `add` creates one asset with a main original."""

    def __init__(self, root: Path, schema: dict[str, tuple[str, ...]] | None = None) -> None:
        self.path = root / f"{PRIVATE_NAME}.photoslibrary"
        self.originals = self.path / "originals"
        self.originals.mkdir(parents=True)
        self.database = self.path / "database" / "Photos.sqlite"
        self.database.parent.mkdir()
        self.count = 0
        with closing(sqlite3.connect(self.database)) as conn, conn:
            create_photos_schema(conn, schema or SCHEMA)
            if schema is None:
                conn.execute(
                    "INSERT INTO Z_METADATA VALUES (1, 'library', ?)",
                    (plistlib.dumps({"PLModelVersion": MODEL_VERSION}),),
                )

    def insert(self, table: str, **values: object) -> None:
        columns, marks = ", ".join(values), ", ".join("?" * len(values))
        with closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", (*values.values(),))

    def resource(self, asset: int, kind: int, subtype: int, **values: object) -> None:
        row: dict[str, object] = {
            "ZLOCALAVAILABILITY": 1,
            "ZREMOTEAVAILABILITY": 1,
            "ZDATALENGTH": 100,
            **values,
        }
        self.insert(
            "ZINTERNALRESOURCE",
            ZASSET=asset,
            ZRESOURCETYPE=kind,
            ZDATASTORESUBTYPE=subtype,
            **row,
        )

    def add(
        self,
        local: object = 1,
        remote: object = 1,
        *,
        on_disk: bool = True,
        length: object = 100,
        original_size: object = 100,
        main: bool = True,
        attributes: dict[str, object] | None = None,
        **asset: object,
    ) -> int:
        self.count += 1
        number = self.count
        row: dict[str, object] = {
            "ZUUID": _uuid(number),
            "ZTRASHEDSTATE": 0,
            "ZDIRECTORY": "A",
            "ZFILENAME": f"private-{number}.heic",
            "ZSAVEDASSETTYPE": 6,
            **asset,
        }
        self.insert("ZASSET", Z_PK=number, **row)
        self.insert(
            "ZADDITIONALASSETATTRIBUTES",
            ZASSET=number,
            ZORIGINALFILESIZE=original_size,
            **(attributes or {"ZSYNDICATIONHISTORY": 0}),
        )
        if main:
            self.resource(
                number,
                0,
                1,
                ZLOCALAVAILABILITY=local,
                ZREMOTEAVAILABILITY=remote,
                ZDATALENGTH=length,
            )
        if on_disk:
            folder = self.originals / str(row["ZDIRECTORY"])
            folder.mkdir(exist_ok=True)
            (folder / str(row["ZFILENAME"])).touch()
        return number


@pytest.fixture
def library(tmp_path: Path) -> Library:
    return Library(tmp_path)


def _osxphotos(
    *numbers: int, stdout: str | None = None, returncode: int = 0, version: str = VERSION_TEXT
) -> Runner:
    listing = "uuid\r\n" + "".join(f"{_uuid(n)}\r\n" for n in numbers)

    def run(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs["shell"] is False and kwargs["timeout"] > 0
        if cmd[1:] == ["--version"]:
            return subprocess.CompletedProcess(cmd, 0, version, "")
        text = listing if stdout is None else stdout
        return subprocess.CompletedProcess(cmd, returncode, text, f"{PRIVATE_NAME} failed")

    return run


@pytest.fixture(autouse=True)
def _stub_tools(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(script, "resolve_trusted_binary", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(script, "read_macos_version", lambda: ("26.1", "25B78"))
    monkeypatch.setattr(subprocess, "run", _osxphotos())
    yield


def _run(
    library: Library, capsys: pytest.CaptureFixture[str], *arguments: str
) -> tuple[int, str, str]:
    code = script.main(["--library", str(library.path), *arguments])
    captured = capsys.readouterr()
    for text in (captured.out, captured.err):
        assert PRIVATE_NAME not in text
        assert "private-" not in text
        assert "ABCDEF00" not in text.upper()
    return code, captured.out, captured.err


def _report(library: Library, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    code, out, err = _run(library, capsys)
    assert (code, err) == (0, "")
    report = json.loads(out)
    assert isinstance(report, dict)
    return report


def _files(report: dict[str, Any]) -> dict[tuple[object, str], int]:
    rows = report["main_originals"]["files"]
    return {(row["local_availability"], row["file"]): row["count"] for row in rows}


def _outside(report: dict[str, Any]) -> dict[tuple[object, str], int]:
    rows = report["main_originals"]["outside_originals_folder"]
    return {(row["local_availability"], row["location"]): row["count"] for row in rows}


def test_groups_every_combination_and_leaves_out_recently_deleted(
    library: Library, capsys: pytest.CaptureFixture[str]
) -> None:
    first = library.add(1, 1, length=10)
    library.add(1, 1, length=5)
    library.add(-1, 1, length=7, on_disk=False)
    library.add(-32768, 0, length=None, on_disk=False)
    library.add(None, None, length=3, on_disk=False)
    library.resource(first, 4, 17, ZDATALENGTH=50)
    library.add(-1, 1, length=1000, ZTRASHEDSTATE=1)
    rows = _report(library, capsys)["resources"]
    keys = (
        "resource_type",
        "data_store_subtype",
        "local_availability",
        "remote_availability",
        "count",
        "data_length",
    )
    assert [tuple(row[key] for key in keys) for row in rows] == [
        (0, 1, -32768, 0, 1, 0),
        (0, 1, -1, 1, 1, 7),
        (0, 1, 1, 1, 2, 15),
        (0, 1, None, None, 1, 3),
        (4, 17, 1, 1, 1, 50),
    ]


def test_reads_changes_that_are_only_in_the_wal(
    library: Library, capsys: pytest.CaptureFixture[str]
) -> None:
    with closing(sqlite3.connect(library.database)) as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("SELECT COUNT(*) FROM ZASSET").fetchone()  # Keeps the WAL file open.
        library.add()
        assert library.database.with_name("Photos.sqlite-wal").stat().st_size > 0
        assert _report(library, capsys)["main_originals"]["count"] == 1


def test_compares_local_availability_with_the_file(
    library: Library, capsys: pytest.CaptureFixture[str]
) -> None:
    library.add(1)
    library.add(1)
    library.add(1, on_disk=False)
    library.add(-1)
    library.add(-1, on_disk=False)
    library.add(-1, on_disk=False, ZDIRECTORY="NoSuchFolder")
    report = _report(library, capsys)
    assert _files(report) == {
        (1, "present"): 2,
        (1, "missing"): 1,
        (-1, "present"): 1,
        (-1, "missing"): 2,
    }
    assert _outside(report) == {}
    assert report["main_originals"]["count"] == 6


@pytest.mark.parametrize(
    ("directory", "name"),
    [
        ("..", "secret.heic"),
        ("A/../..", "secret.heic"),
        ("A", ".."),
        ("A", "../secret.heic"),
        ("A", "/secret.heic"),
        ("A", ""),
        ("A", None),
        (None, "secret.heic"),
        ("A", "nul\0.heic"),
        (7, "secret.heic"),
    ],
)
def test_unsafe_path_is_never_looked_up(
    library: Library,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    directory: object,
    name: object,
) -> None:
    library.add(on_disk=False, ZDIRECTORY=directory, ZFILENAME=name)
    looked_up: list[int] = []
    real_stat = os.stat

    def stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        # PinnedDir uses dir_fd, which indicates a safe lookup.
        if "dir_fd" in kwargs:
            looked_up.append(1)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    assert _files(_report(library, capsys)) == {(1, "unsafe_path"): 1}
    assert looked_up == []
    library.add()
    assert _files(_report(library, capsys))[1, "present"] == 1
    assert len(looked_up) == 1  # The recorder does see a lookup of a safe path.


def test_other_file_types_and_failed_lookups_are_not_missing(
    library: Library, capsys: pytest.CaptureFixture[str]
) -> None:
    library.add(on_disk=False, ZFILENAME="folder")
    library.add(on_disk=False, ZFILENAME="link")
    library.add(on_disk=False, ZFILENAME="x" * 5000)
    (library.originals / "A" / "folder").mkdir(parents=True)
    (library.originals / "A" / "link").symlink_to(library.database)
    assert _files(_report(library, capsys)) == {(1, "not_a_file"): 2, (1, "unreadable"): 1}


def test_originals_outside_the_folder_are_counted_separately(
    library: Library, capsys: pytest.CaptureFixture[str]
) -> None:
    shared_with_you = {"ZSYNDICATIONIDENTIFIER": "x", "ZSYNDICATIONHISTORY": 0}
    saved = {"ZSYNDICATIONIDENTIFIER": "x", "ZSYNDICATIONHISTORY": 1}
    library.add(-1, on_disk=False, ZDIRECTORY="/Volumes/Private/Photos")
    library.add(-1, on_disk=False, ZSAVEDASSETTYPE=10)
    library.add(1, on_disk=False, attributes=shared_with_you)
    library.add(1, on_disk=False, attributes=saved)
    library.add(1, on_disk=False, ZMOMENTSHARE=4)
    library.add(1, ZMOMENTSHARE=4)
    report = _report(library, capsys)
    assert _outside(report) == {
        (-1, "referenced"): 2,
        (1, "shared_with_you"): 1,
        (1, "shared_moment"): 1,
    }
    assert _files(report) == {(1, "missing"): 1, (1, "present"): 1}


def test_compares_missing_originals_with_osxphotos(
    library: Library, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    both = library.add(-1, on_disk=False, ZUUID=_uuid(1).lower())
    library.add(-1, on_disk=False)
    library.add(None, on_disk=False)
    only_osxphotos = library.add(1)
    without_main = library.add(main=False)
    library.add(1)
    calls: list[list[str]] = []
    stub = _osxphotos(both, only_osxphotos, without_main)

    def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return stub(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    report = _report(library, capsys)
    assert report["osxphotos_missing"] == {
        "status": "ok",
        "both": 1,
        "database_only": 2,
        "osxphotos_only": 1,
        "without_main_original": 1,
    }
    query = ["query", "--library", str(library.path), "--missing", "--field", "uuid", "{uuid}"]
    assert ["/usr/bin/osxphotos", *query] in calls


def _raising(error: Exception) -> Runner:
    def run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise error

    return run


@pytest.mark.parametrize(
    ("runner", "reason"),
    [
        (_raising(OSError(PRIVATE_NAME)), "failed"),
        (_raising(subprocess.TimeoutExpired(PRIVATE_NAME, 1)), "timeout"),
        (_osxphotos(returncode=1), "failed"),
        (_osxphotos(stdout=""), "unexpected_output"),
        (_osxphotos(stdout=f"uuid\n{PRIVATE_NAME}\n"), "unexpected_output"),
    ],
)
def test_osxphotos_failure_keeps_the_rest_of_the_report(
    library: Library,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    runner: Runner,
    reason: str,
) -> None:
    library.add()
    monkeypatch.setattr(subprocess, "run", runner)
    report = _report(library, capsys)
    assert report["osxphotos_missing"] == {"status": "not_available", "reason": reason}
    assert _files(report) == {(1, "present"): 1}


def test_osxphotos_not_installed(
    library: Library, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(name: str) -> str:
        raise UnsafePathError(name)

    monkeypatch.setattr(script, "resolve_trusted_binary", missing)
    report = _report(library, capsys)
    assert report["osxphotos_missing"] == {"status": "not_available", "reason": "not_installed"}
    assert report["versions"]["osxphotos"] is None


def test_versions(
    library: Library, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = {
        "macos_build": "25B78",
        "macos_version": "26.1",
        "osxphotos": "0.78.3",
        "photos_model_version": MODEL_VERSION,
    }
    assert _report(library, capsys)["versions"] == expected
    monkeypatch.setattr(subprocess, "run", _osxphotos(version=PRIVATE_NAME))
    assert _report(library, capsys)["versions"] == {**expected, "osxphotos": None}


def test_counts_sizes_and_photos_without_a_main_original(
    library: Library, capsys: pytest.CaptureFixture[str]
) -> None:
    library.add(length=100, original_size=100)
    library.add(length=None)
    library.add(length=0)
    library.add(length=0, original_size=0)
    library.add(length=99)
    library.add(length=99, original_size=None)
    shared = library.add(main=False)
    library.resource(shared, 0, 3)
    library.add(main=False)
    library.add(main=False, ZTRASHEDSTATE=1)
    report = _report(library, capsys)
    assert report["main_originals"]["data_length"] == {
        "empty": 1,
        "zero": 2,
        "differs_from_original_file_size": 1,
        "original_file_size_empty": 1,
    }
    assert report["photos_without_main_original"] == 2


def test_fixture_holds_combinations_and_versions_only(
    library: Library, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    library.add(1, length=12345)
    library.add(1, length=12345)
    library.add(-1, 0, on_disk=False)
    library.add(-1, 0, on_disk=False, ZSAVEDASSETTYPE=10)
    target = tmp_path / "19320.json"
    code, out, err = _run(library, capsys, "--fixture", str(target))
    assert code == 0 and "fixture" in err
    assert json.loads(out)["main_originals"]["count"] == 4
    text = target.read_text(encoding="utf-8")
    assert text.endswith("}\n")
    resource = {"resource_type": 0, "data_store_subtype": 1}
    assert json.loads(text) == {
        "format_version": 1,
        "versions": json.loads(out)["versions"],
        "resources": [
            {**resource, "local_availability": -1, "remote_availability": 0},
            {**resource, "local_availability": 1, "remote_availability": 1},
        ],
        "main_originals": {
            "files": [
                {"local_availability": -1, "file": "missing"},
                {"local_availability": 1, "file": "present"},
            ],
            "outside_originals_folder": [{"local_availability": -1, "location": "referenced"}],
        },
    }


def test_fixture_is_replaced_only_with_force(
    library: Library,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    target = tmp_path / "private-name.json"
    target.write_text("old", encoding="utf-8")
    code, out, err = _run(library, capsys, "--fixture", str(target))
    assert (code, out) == (1, "") and "--force" in err
    assert target.read_text(encoding="utf-8") == "old"
    assert _run(library, capsys, "--fixture", str(target), "--force")[0] == 0
    assert json.loads(target.read_text(encoding="utf-8"))["format_version"] == 1


def test_fixture_that_cannot_be_written(
    library: Library, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    target = tmp_path / "private-folder" / "x.json"
    code, out, err = _run(library, capsys, "--fixture", str(target))
    assert (code, out) == (1, "") and "could not be written" in err
    code, out, err = _run(library, capsys, "--fixture", str(tmp_path), "--force")
    assert (code, out) == (1, "") and "could not be written" in err
    code, out, err = _run(library, capsys, "--fixture", "private-\0.json")
    assert (code, out) == (1, "") and err.startswith("ERROR: The fixture")


def test_library_is_left_unchanged(
    library: Library, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    library.add()

    def state() -> dict[str, bytes | None]:
        files = tmp_path.rglob("*")
        return {str(p): p.read_bytes() if p.is_file() else None for p in files}

    before = state()
    assert _run(library, capsys)[0] == 0
    inside = str(library.originals / "x.json")
    code, _, err = _run(library, capsys, "--fixture", inside, "--force")
    assert code == 1 and "inside the library" in err
    assert state() == before


@pytest.mark.parametrize(
    ("table", "column"),
    [
        (table, column)
        for table, columns in script.NEEDED_COLUMNS.items()
        for column in (None, *columns)
    ],
)
def test_missing_column_is_named(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, table: str, column: str | None
) -> None:
    schema = dict(SCHEMA)
    if column is None:
        del schema[table]
        expected = f"{table}.{script.NEEDED_COLUMNS[table][0]}"
    else:
        schema[table] = tuple(name for name in schema[table] if name != column)
        expected = f"{table}.{column}"
    code, out, err = _run(Library(tmp_path, schema), capsys)
    assert (code, out) == (1, "") and expected in err


def test_unreadable_database(library: Library, capsys: pytest.CaptureFixture[str]) -> None:
    library.database.write_bytes(b"not a database" * 100)
    code, out, err = _run(library, capsys)
    assert (code, out) == (1, "") and "could not be read" in err
    library.database.unlink()
    code, out, err = _run(library, capsys)
    assert (code, out) == (1, "") and "could not be read" in err


def test_access_denied(
    library: Library, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(path: Path) -> object:
        raise TCCPermissionError(str(path))

    monkeypatch.setattr(script, "open_photos_sqlite_readonly", denied)
    code, out, err = _run(library, capsys)
    assert (code, out) == (1, "") and "Full Disk Access" in err


def test_missing_originals_folder_is_an_error(
    library: Library, capsys: pytest.CaptureFixture[str]
) -> None:
    library.originals.rmdir()
    code, out, err = _run(library, capsys)
    assert (code, out) == (1, "") and "`originals`" in err


def test_originals_folder_without_access(
    library: Library, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    real_scandir = os.scandir

    def scandir(path: Any = ".") -> Any:
        if path == library.originals:
            raise PermissionError(str(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    code, out, err = _run(library, capsys)
    assert (code, out) == (1, "") and "Full Disk Access" in err


def test_text_in_a_number_column_is_not_printed(
    library: Library, capsys: pytest.CaptureFixture[str]
) -> None:
    library.add(PRIVATE_NAME)
    code, out, err = _run(library, capsys)
    assert (code, out) == (1, "") and "not a whole number" in err


def test_wrong_arguments_are_not_repeated(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        script.main(["--library", "Private", "Family", "Library.photoslibrary"])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "Family" not in err and "quote" in err


def test_symlink_dir_and_empty_component_are_unsafe_path(
    library: Library, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    target = tmp_path / "outside"
    target.mkdir()
    (target / "a.jpg").write_bytes(b"img")
    link = library.originals / "linkdir"
    link.symlink_to(target)
    library.add(on_disk=False, ZDIRECTORY="linkdir", ZFILENAME="a.jpg")
    library.add(on_disk=False, ZDIRECTORY="A//B", ZFILENAME="b.jpg")
    library.add(on_disk=False, ZDIRECTORY=".", ZFILENAME="c.jpg")
    assert _files(_report(library, capsys)) == {(1, "unsafe_path"): 3}


def test_symlinked_originals_folder_is_refused_without_path(
    library: Library, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    outside = tmp_path / "real-originals"
    outside.mkdir()
    library.originals.rmdir()
    library.originals.symlink_to(outside)
    code, out, err = _run(library, capsys)
    assert (code, out) == (1, "") and "`originals`" in err
    assert str(tmp_path) not in err


def test_file_as_directory_component_is_unsafe_path(
    library: Library, capsys: pytest.CaptureFixture[str]
) -> None:
    (library.originals / "notadir").write_bytes(b"x")
    library.add(on_disk=False, ZDIRECTORY="notadir", ZFILENAME="a.jpg")
    assert _files(_report(library, capsys)) == {(1, "unsafe_path"): 1}


def test_fixture_force_replaces_symlink_without_writing_target(
    library: Library, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    victim = tmp_path / "victim.json"
    victim.write_text("keep", encoding="utf-8")
    link = tmp_path / "fixture.json"
    link.symlink_to(victim)
    assert _run(library, capsys, "--fixture", str(link), "--force")[0] == 0
    assert not link.is_symlink()
    assert json.loads(link.read_text(encoding="utf-8"))["format_version"] == 1
    assert victim.read_text(encoding="utf-8") == "keep"


def test_symlink_inside_library_pointing_outside_is_refused(
    library: Library, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    outside = tmp_path / "outside.json"
    outside.write_text("keep", encoding="utf-8")
    link = library.originals / "fixture.json"
    link.symlink_to(outside)
    code, out, err = _run(library, capsys, "--fixture", str(link), "--force")
    assert (code, out) == (1, "") and "inside the library" in err
    assert link.is_symlink() and outside.read_text(encoding="utf-8") == "keep"
