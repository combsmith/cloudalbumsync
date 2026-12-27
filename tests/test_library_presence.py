"""When a photo left Apple Photos, and whether it was in the iCloud Shared Library (#239)."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cloudalbumsync._safe_io import PinnedDir
from cloudalbumsync.archive_manifest import (
    MANIFEST_NAME,
    ArchiveManifest,
    ManifestAsset,
    write_manifest,
)
from cloudalbumsync.cli import main
from cloudalbumsync.config import load_config, render_default_config
from cloudalbumsync.models import (
    AppConfig,
    BridgeRunResult,
    LibraryChanges,
    SpoolRunResult,
    SyncedAssetRecord,
    TransferRunResult,
)
from cloudalbumsync.photos_jxa import SNAPSHOT_FILE, load_shared_library_flags
from cloudalbumsync.sync_db import SYNC_STATE_DB_NAME, SyncStateStore

LIB_A = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"
LIB_B = "BBBBBBBB-BBBB-4BBB-8BBB-BBBBBBBBBBBB"
U1 = "11111111-1111-4111-8111-11111111111A"
U2 = "22222222-2222-4222-8222-22222222222B"
U3 = "33333333-3333-4333-8333-33333333333C"
WARNING = (
    "WARNING: could not record which photos left Apple Photos; "
    "the export continues and the next run tries again\n"
)

Rows = dict[str, tuple[bool | None, float | None]]


def _rows(state_dir: Path, library: str = LIB_A) -> Rows:
    """Shared Library flag and missing time of each recorded photo of `library`."""
    with contextlib.closing(sqlite3.connect(state_dir / SYNC_STATE_DB_NAME)) as conn:
        found = conn.execute(
            "SELECT uuid, shared_library, missing_since FROM library_presence "
            "WHERE library_uuid = ?",
            (library,),
        ).fetchall()
    return {uid: (None if flag is None else bool(flag), since) for uid, flag, since in found}


@pytest.fixture
def store(tmp_path: Path) -> SyncStateStore:
    return SyncStateStore(tmp_path.resolve() / "state")


# --------------------------------------------------------------------------- the update


def test_leaving_returning_and_leaving_again(store: SyncStateStore) -> None:
    update = store.update_library_presence
    assert update(LIB_A, {U1: True, U2: False}, snapshot_ts=100.0) == LibraryChanges(0, 0)
    assert _rows(store.state_dir) == {U1: (True, None), U2: (False, None)}

    assert update(LIB_A, {U2: False}, snapshot_ts=200.0) == LibraryChanges(left=1, returned=0)
    assert update(LIB_A, {U2: False}, snapshot_ts=300.0) == LibraryChanges(0, 0)
    assert _rows(store.state_dir) == {U1: (True, 200.0), U2: (False, None)}

    changes = update(LIB_A, {U1: False, U2: False}, snapshot_ts=400.0)
    assert changes == LibraryChanges(left=0, returned=1)
    assert _rows(store.state_dir)[U1] == (False, None)

    assert update(LIB_A, {U2: False}, snapshot_ts=500.0) == LibraryChanges(left=1, returned=0)
    assert _rows(store.state_dir)[U1] == (False, 500.0)


def test_record_keeps_the_last_flag_from_before_the_photo_left(store: SyncStateStore) -> None:
    for ts, flag in ((100.0, None), (200.0, False), (300.0, True)):
        store.update_library_presence(LIB_A, {U1: flag, U2: None}, snapshot_ts=ts)
        assert _rows(store.state_dir)[U1] == (flag, None)
    store.update_library_presence(LIB_A, {U2: None}, snapshot_ts=400.0)
    assert _rows(store.state_dir) == {U1: (True, 400.0), U2: (None, None)}


def test_uuids_are_compared_in_upper_case(store: SyncStateStore) -> None:
    store.update_library_presence(LIB_A.lower(), {U1.lower(): True, U2: True}, snapshot_ts=100.0)
    changes = store.update_library_presence(
        LIB_A, {U1: True, U2: True}, snapshot_ts=200.0, gone_before=[U1.lower(), U3.lower()]
    )
    assert changes == LibraryChanges(0, 0)
    assert _rows(store.state_dir) == {U1: (True, None), U2: (True, None), U3: (None, 200.0)}


def test_photo_gone_before_the_first_record_starts_there(store: SyncStateStore) -> None:
    changes = store.update_library_presence(
        LIB_A, {U1: True, U2: True}, snapshot_ts=100.0, gone_before=[U2, U3]
    )
    # It did not leave in this run, and a photo that is in the snapshot is not gone.
    assert changes == LibraryChanges(0, 0)
    expected: Rows = {U1: (True, None), U2: (True, None), U3: (None, 100.0)}
    assert _rows(store.state_dir) == expected
    store.update_library_presence(LIB_A, {U1: True, U2: True}, snapshot_ts=200.0, gone_before=[U3])
    assert _rows(store.state_dir) == expected
    changes = store.update_library_presence(
        LIB_A, {U1: True, U2: True, U3: False}, snapshot_ts=300.0, gone_before=[U3]
    )
    assert changes == LibraryChanges(left=0, returned=1)
    assert _rows(store.state_dir)[U3] == (False, None)


def test_changed_library_and_back(store: SyncStateStore) -> None:
    store.update_library_presence(LIB_A, {U1: True, U2: False}, snapshot_ts=100.0)
    store.update_library_presence(LIB_A, {U1: True}, snapshot_ts=200.0)
    before = _rows(store.state_dir)

    # The manifest of library B lists every synced photo, so also those of library A.
    changes = store.update_library_presence(
        LIB_B, {U3: None}, snapshot_ts=300.0, gone_before=[U1, U2]
    )
    assert changes == LibraryChanges(0, 0)
    assert _rows(store.state_dir) == before
    assert _rows(store.state_dir, LIB_B) == {U3: (None, None)}

    changes = store.update_library_presence(LIB_A, {U2: False}, snapshot_ts=400.0, gone_before=[U3])
    assert changes == LibraryChanges(left=1, returned=1)
    assert _rows(store.state_dir) == {U1: (True, 400.0), U2: (False, None)}
    assert _rows(store.state_dir, LIB_B) == {U3: (None, None)}


def test_same_photo_in_two_libraries_has_two_records(store: SyncStateStore) -> None:
    store.update_library_presence(LIB_A, {U1: True}, snapshot_ts=100.0)
    store.update_library_presence(LIB_B, {U1: False, U2: False}, snapshot_ts=200.0)
    store.update_library_presence(LIB_B, {U2: False}, snapshot_ts=300.0)
    assert _rows(store.state_dir) == {U1: (True, None)}
    assert _rows(store.state_dir, LIB_B)[U1] == (False, 300.0)


def test_synced_photo_without_a_record_is_not_missing(store: SyncStateStore) -> None:
    store.upsert_synced_assets([SyncedAssetRecord(U1, 1.0, "sig", ("a.heic",), 1.0)])
    store.update_library_presence(LIB_A, {U2: None}, snapshot_ts=100.0)
    assert _rows(store.state_dir) == {U2: (None, None)}


def test_photo_archived_only_after_it_left_keeps_its_time(store: SyncStateStore) -> None:
    store.update_library_presence(LIB_A, {U1: True, U2: None}, snapshot_ts=100.0)
    store.update_library_presence(LIB_A, {U2: None}, snapshot_ts=200.0)
    # Its files were still in the spool.
    store.upsert_synced_assets([SyncedAssetRecord(U1, 1.0, "sig", ("a.heic",), 250.0)])
    store.update_library_presence(LIB_A, {U2: None}, snapshot_ts=300.0)
    assert _rows(store.state_dir)[U1] == (True, 200.0)


def test_empty_snapshot_records_nothing(store: SyncStateStore) -> None:
    store.update_library_presence(LIB_A, {U1: True}, snapshot_ts=100.0)
    assert store.update_library_presence(LIB_A, {}, snapshot_ts=200.0, gone_before=[U2]) is None
    assert _rows(store.state_dir) == {U1: (True, None)}


def test_clock_that_was_set_back_leaves_no_time_in_the_future(store: SyncStateStore) -> None:
    store.update_library_presence(LIB_A, {U1: True, U2: None}, snapshot_ts=100.0)
    store.update_library_presence(LIB_A, {U2: None}, snapshot_ts=900.0)
    changes = store.update_library_presence(LIB_A, {U2: None}, snapshot_ts=500.0)
    assert changes == LibraryChanges(0, 0)
    assert _rows(store.state_dir)[U1] == (True, 500.0)


def test_failing_write_changes_nothing(store: SyncStateStore) -> None:
    store.update_library_presence(LIB_A, {U1: True, U2: None}, snapshot_ts=100.0)
    before = _rows(store.state_dir)
    with contextlib.closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute(
            "CREATE TRIGGER stop BEFORE INSERT ON library_presence "
            f"WHEN NEW.uuid = '{U3}' BEGIN SELECT RAISE(ABORT, 'stop'); END"
        )
    with pytest.raises(sqlite3.Error, match="stop"):
        store.update_library_presence(LIB_A, {U2: True, U3: None}, snapshot_ts=200.0)
    assert _rows(store.state_dir) == before


# --------------------------------------------------------------------------- the snapshot


def test_loader_treats_a_missing_or_odd_flag_as_unknown(tmp_path: Path) -> None:
    rows: dict[str, dict[str, object]] = {
        U1.lower(): {"shared_library": True},
        U2: {"shared_library": False},
        U3: {},
        LIB_A: {"shared_library": None},
        LIB_B: {"shared_library": "yes"},
    }
    (tmp_path / SNAPSHOT_FILE).write_text(json.dumps(rows), encoding="utf-8")
    flags = load_shared_library_flags(tmp_path.resolve())
    assert flags == {U1: True, U2: False, U3: None, LIB_A: None, LIB_B: None}


@pytest.mark.parametrize("text", [None, "", "{", "[]", "7", f'{{"{U1}": 1}}'])
def test_loader_returns_nothing_for_an_unreadable_snapshot(
    tmp_path: Path, text: str | None
) -> None:
    if text is not None:
        (tmp_path / SNAPSHOT_FILE).write_text(text, encoding="utf-8")
    assert load_shared_library_flags(tmp_path.resolve()) == {}


# --------------------------------------------------------------------------- the commands


class Cas:
    """Runs commands with a fake Photos library; everything outside the Mac is replaced."""

    def __init__(self, path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        self.path = path
        self.cfg: AppConfig = load_config(path)
        self.capsys = capsys
        self.library = LIB_A
        self.photos: dict[str, bool | None] = {U1: True, U2: False}
        self.err = ""

    def schema(self, _path: Path) -> dict[str, Any]:
        return {"library_uuid": self.library}

    def snapshot(self, *_args: object) -> str:
        return json.dumps({uid: {"shared_library": flag} for uid, flag in self.photos.items()})

    def __call__(self, *argv: str) -> dict[str, dict[str, Any]]:
        """Run a command that must succeed and return its phase results by name."""
        assert main(["--config", str(self.path), *argv]) == 0
        captured = self.capsys.readouterr()
        self.err = captured.err
        phases: dict[str, dict[str, Any]] = {}
        text, decoder = captured.out.strip(), json.JSONDecoder()
        while text:
            document, end = decoder.raw_decode(text)
            phases |= document
            text = text[end:].strip()
        return phases

    def counts(self, *argv: str) -> tuple[object, object]:
        spool = self(*argv)["spool"]
        return spool["photos_left"], spool["photos_returned"]

    def rows(self, library: str = LIB_A) -> Rows:
        return _rows(self.cfg.state_dir, library)

    def write_manifest(self, library: str, **in_library: bool) -> None:
        by_name = {"u1": U1, "u2": U2, "u3": U3}
        assets = tuple(
            ManifestAsset(by_name[name], (f"{name}.heic",), 1.0, "sig", None, in_library=present)
            for name, present in in_library.items()
        )
        with PinnedDir(self.cfg.state_dir, create=True) as state:
            write_manifest(state, ArchiveManifest(library, 1.0, assets))


@pytest.fixture
def cas(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Iterator[Cas]:
    root = tmp_path.resolve()
    path = root / "config.yaml"
    path.write_text(
        render_default_config()
        .replace("~/Library/Application Support/CloudAlbumSync", str(root / "state"))
        .replace("~/Library/Caches/CloudAlbumSync/spool", str(root / "spool"))
        .replace("~/Pictures/Photos Library.photoslibrary", str(root / "none.photoslibrary")),
        encoding="utf-8",
    )
    path.chmod(0o600)
    run = Cas(path, capsys)
    cli = "cloudalbumsync.cli."
    with (
        patch(cli + "check_osxphotos_cli"),
        patch(cli + "verify_photos_library_schema", side_effect=run.schema),
        patch("cloudalbumsync.photos_jxa._run_snapshot_script", side_effect=run.snapshot),
        patch(cli + "run_spool_export", return_value=SpoolRunResult("ok")),
        patch(cli + "run_transfer", return_value=TransferRunResult("ok")),
        patch(cli + "_run_bridge_phase", return_value=BridgeRunResult("ok")),
        patch(cli + "send_notification"),
    ):
        yield run


@pytest.mark.parametrize("command", ["sync", "export"])
def test_run_records_the_snapshot_and_reports_the_counts(cas: Cas, command: str) -> None:
    assert cas.counts(command) == (0, 0)
    assert cas.rows() == {U1: (True, None), U2: (False, None)}

    del cas.photos[U1]
    assert cas.counts(command) == (1, 0)
    saved_at = (cas.cfg.state_dir / SNAPSHOT_FILE).stat().st_mtime
    assert cas.rows() == {U1: (True, saved_at), U2: (False, None)}

    cas.photos = {U1: None}
    assert cas.counts(command) == (1, 1)
    assert cas.rows()[U1] == (None, None)
    assert "WARNING" not in cas.err


def test_photo_the_manifest_lists_as_gone_is_recorded(cas: Cas) -> None:
    cas.photos = {U1: None}
    cas.write_manifest(LIB_A.lower(), u1=False, u2=True, u3=False)
    assert cas.counts("sync") == (0, 0)
    rows = cas.rows()
    assert set(rows) == {U1, U3}
    assert rows[U1] == (None, None)
    assert rows[U3][0] is None
    assert rows[U3][1] is not None


def test_manifest_of_another_library_is_ignored(cas: Cas) -> None:
    cas("sync")
    before = cas.rows()
    cas.library, cas.photos = LIB_B, {U3: False}
    cas.write_manifest(LIB_A, u1=False, u2=False)
    assert cas.counts("sync") == (0, 0)
    assert cas.rows() == before
    assert cas.rows(LIB_B) == {U3: (False, None)}


def test_damaged_manifest_does_not_stop_the_record(cas: Cas) -> None:
    cas.cfg.state_dir.mkdir(parents=True)
    (cas.cfg.state_dir / MANIFEST_NAME).write_text("{", encoding="utf-8")
    assert cas.counts("export") == (0, 0)
    assert set(cas.rows()) == {U1, U2}


@pytest.mark.parametrize("argv", [("sync", "--dry-run"), ("export", "--dry-run")])
def test_dry_run_records_nothing(cas: Cas, argv: tuple[str, ...]) -> None:
    cas("export")
    before = cas.rows()
    cas.photos = {U3: True}
    assert cas.counts(*argv) == (None, None)
    assert cas.rows() == before


@pytest.mark.parametrize("command", ["flush", "transfer", "bridge"])
def test_commands_without_a_forced_refresh_record_nothing(cas: Cas, command: str) -> None:
    cas("export")
    before = cas.rows()
    cas.photos = {U3: True}
    assert "spool" not in cas(command)
    assert cas.rows() == before


def test_empty_snapshot_of_a_run_records_nothing(cas: Cas) -> None:
    cas("export")
    before = cas.rows()
    cas.photos = {}
    assert cas.counts("export") == (None, None)
    assert cas.rows() == before
    assert "WARNING" not in cas.err


def test_database_of_an_earlier_version_gets_the_table(cas: Cas) -> None:
    store = SyncStateStore(cas.cfg.state_dir)
    store.upsert_synced_assets([SyncedAssetRecord(U3, 1.0, "sig", ("a.heic",), 1.0)])
    with contextlib.closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute("DROP TABLE library_presence")
    assert cas.counts("export") == (0, 0)
    assert set(cas.rows()) == {U1, U2}
    assert list(store.list_synced()) == [U3]


@pytest.mark.parametrize("command", ["sync", "export"])
@pytest.mark.parametrize("error", [sqlite3.OperationalError, OSError, ValueError])
def test_problem_with_the_record_gives_one_fixed_warning(
    cas: Cas, command: str, error: Callable[[str], Exception]
) -> None:
    target = "cloudalbumsync.cli.SyncStateStore.update_library_presence"
    with patch(target, side_effect=error("private name")):
        phases = cas(command)
    assert phases["spool"]["status"] == "ok"
    assert (phases["spool"]["photos_left"], phases["spool"]["photos_returned"]) == (None, None)
    assert ("bridge" in phases) == (command == "sync")
    assert cas.err.count("WARNING") == 1
    assert WARNING in cas.err
    assert "private name" not in cas.err


def test_recording_leaves_the_manifest_and_snapshot_alone(cas: Cas) -> None:
    cas.write_manifest(LIB_A, u1=True, u3=False)
    manifest = cas.cfg.state_dir / MANIFEST_NAME
    os.utime(manifest, (1234.0, 1234.0))
    before = manifest.read_bytes()
    cas("export")
    assert (manifest.read_bytes(), manifest.stat().st_mtime) == (before, 1234.0)
    assert (cas.cfg.state_dir / SNAPSHOT_FILE).read_text(encoding="utf-8") == cas.snapshot()


def test_status_and_doctor_do_not_show_the_counts(cas: Cas) -> None:
    cas("export")
    del cas.photos[U1]
    assert cas.counts("export") == (1, 0)
    for argv in (["status", "--json"], ["doctor", "--redact"]):
        main(["--config", str(cas.path), *argv])
        out = cas.capsys.readouterr().out
        assert out
        for name in ("photos_left", "photos_returned", "library_presence"):
            assert name not in out
