"""Unselected burst frames must be snapshotted, synced once, and then skipped like other photos."""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import subprocess
import sys
import types
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from cloudalbumsync.ledger import ProvenanceLedger
from cloudalbumsync.models import (
    AppConfig,
    ImmichConfig,
    LedgerEntry,
    NasConfig,
    PhotosConfig,
    PhotoSnapshotItem,
    SpoolConfig,
)
from cloudalbumsync.photos_jxa import (
    SNAPSHOT_FILE,
    SNAPSHOT_PY_SNIPPET,
    _load_snapshot_file,
)
from cloudalbumsync.reconciler import reconcile_operations
from cloudalbumsync.spool import record_export_signatures
from cloudalbumsync.sync_db import (
    SKIP_UUIDS_FILE,
    SyncStateStore,
    asset_signature,
    load_current_signatures,
)
from cloudalbumsync.transfer import run_transfer

SELECTED = "11111111-1111-4111-8111-11111111111A"
SELECTED_2 = "22222222-2222-4222-8222-22222222222B"
UNSELECTED = "33333333-3333-4333-8333-33333333333C"
UNSELECTED_2 = "44444444-4444-4444-8444-44444444444D"
ORDINARY = "55555555-5555-4555-8555-55555555555E"
LIB_UUID = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"
T0 = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
T1 = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
SNAPSHOT_FIELDS = {
    "uuid",
    "original_filename",
    "date",
    "albums",
    "album_paths",
    "keywords",
    "favorite",
    "mod_ts",
    "user_albums",
    "hidden",
    "persons",
    "shared_library",
}


@dataclass
class _AlbumInfo:
    """Stand-in for `osxphotos.AlbumInfo`."""

    uuid: str
    title: str
    folder_names: list[str] = field(default_factory=list)


@dataclass
class _Photo:
    """Stand-in for `osxphotos.PhotoInfo`; `burst_photos` never includes the photo itself."""

    uuid: str
    original_filename: str = "IMG_0001.HEIC"
    date: datetime = T0
    date_modified: datetime | None = T0
    albums: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    favorite: bool = False
    selected: bool = True
    intrash: bool = False
    hidden: bool = False
    persons: list[str] = field(default_factory=list)
    album_info: list[_AlbumInfo] = field(default_factory=list)
    burst_set: list[_Photo] = field(default_factory=list)

    @property
    def burst(self) -> bool:
        return bool(self.burst_set)

    @property
    def burst_photos(self) -> list[_Photo]:
        return [p for p in self.burst_set if p is not self]


def _burst(*frames: _Photo) -> list[_Photo]:
    for frame in frames:
        frame.burst_set = list(frames)
    return list(frames)


def _library() -> list[_Photo]:
    return [
        *_burst(
            _Photo(SELECTED, "IMG_0001.HEIC"),
            _Photo(UNSELECTED, "IMG_0002.HEIC", selected=False),
        ),
        _Photo(ORDINARY, "IMG_0003.HEIC"),
    ]


def _snapshot_stdout(monkeypatch: pytest.MonkeyPatch, library: list[_Photo]) -> str:
    """Execute the real snapshot script against a stub `osxphotos` module."""

    class PhotosDB:
        def __init__(self, dbfile: str) -> None:
            self.dbfile = dbfile

        def photos(self) -> list[_Photo]:
            # Like osxphotos: unselected burst frames and trashed photos are left out.
            return [p for p in library if p.selected and not p.intrash]

        @property
        def album_info_shared(self) -> list[_AlbumInfo]:
            return []

    stub = types.ModuleType("osxphotos")
    stub.PhotosDB = PhotosDB  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "osxphotos", stub)
    monkeypatch.setattr(sys, "argv", ["-c", "Library.photoslibrary"])
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(compile(SNAPSHOT_PY_SNIPPET, "<snapshot>", "exec"), {"__name__": "__main__"})
    return out.getvalue()


def _write_snapshot(
    monkeypatch: pytest.MonkeyPatch, state_dir: Path, library: list[_Photo]
) -> dict[str, PhotoSnapshotItem]:
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / SNAPSHOT_FILE).write_text(_snapshot_stdout(monkeypatch, library), encoding="utf-8")
    return _load_snapshot_file(state_dir)


def _cfg(root: Path) -> AppConfig:
    cfg = AppConfig(
        state_dir=root / "state",
        spool=SpoolConfig(dir=root / "spool"),
        nas=NasConfig(
            host="nas.example.invalid",
            user="sync",
            remote_path="/volume1/photos",
            min_free_backup_bytes=1,
            db_backup_retry_delay_seconds=1,
        ),
        immich=ImmichConfig(mode="disabled"),
        photos=PhotosConfig(library_path=root / "Photos.photoslibrary"),
    )
    cfg.state_dir.mkdir(parents=True)
    cfg.spool.dir.mkdir(parents=True)
    return cfg


def _export_transfer_prune(cfg: AppConfig, store: SyncStateStore, library: list[_Photo]) -> None:
    """Export every frame (as `osxphotos export` does), then run the real transfer and prune."""
    media = {p.uuid: cfg.spool.dir / "2026" / f"{p.uuid[:8]}.heic" for p in library}
    with contextlib.closing(sqlite3.connect(cfg.state_dir / "export.db")) as conn, conn:
        conn.execute("CREATE TABLE export_data (uuid TEXT, filepath TEXT)")
        conn.executemany(
            "INSERT INTO export_data VALUES (?, ?)", [(u, str(p)) for u, p in media.items()]
        )
    (cfg.spool.dir / "2026").mkdir()
    for uid, path in media.items():
        path.write_bytes(uid.encode())
    record_export_signatures(
        cfg.state_dir,
        cfg.spool.dir,
        pre_manifest={},
        pre_signatures=load_current_signatures(cfg.state_dir),
    )

    def mock_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        # Return 0 for dir tests and normal commands; 1 for marker file reads (treat as missing).
        cmd_str = " ".join(cmd) if isinstance(cmd, list) else cmd
        if ".cas-library.json" in cmd_str and "cat" in cmd_str:
            return subprocess.CompletedProcess(
                args=cmd, returncode=1, stdout="", stderr="no such file or directory"
            )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    with patch(
        "cloudalbumsync.transfer.resolve_trusted_binary", side_effect=lambda n: f"/usr/bin/{n}"
    ):
        res = run_transfer(
            cfg, store, library_uuid=LIB_UUID, runner=mock_runner, sleeper=lambda _: None
        )
    assert res.files_pruned == len(library)
    assert not any(path.exists() for path in media.values())


def _next_skip_list(
    monkeypatch: pytest.MonkeyPatch, cfg: AppConfig, store: SyncStateStore, library: list[_Photo]
) -> list[str]:
    _write_snapshot(monkeypatch, cfg.state_dir, library)
    store.write_skip_and_problem_files(current_signatures=load_current_signatures(cfg.state_dir))
    return (cfg.state_dir / SKIP_UUIDS_FILE).read_text(encoding="utf-8").split()


def test_synced_unselected_frame_is_skipped_until_it_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    library = _library()
    unselected = library[1]
    _write_snapshot(monkeypatch, cfg.state_dir, library)
    _export_transfer_prune(cfg, store, library)

    everything = [SELECTED, UNSELECTED, ORDINARY]
    written = (cfg.state_dir / SKIP_UUIDS_FILE).read_text(encoding="utf-8").split()
    assert written == everything
    assert _next_skip_list(monkeypatch, cfg, store, library) == everything

    # Only the changed frame is exported again; its siblings and ordinary photos stay skipped.
    unselected.date_modified = T1
    assert _next_skip_list(monkeypatch, cfg, store, library) == [SELECTED, ORDINARY]
    unselected.date_modified = T0
    assert _next_skip_list(monkeypatch, cfg, store, library) == everything
    unselected.date = T1
    assert _next_skip_list(monkeypatch, cfg, store, library) == [SELECTED, ORDINARY]


def test_frame_synced_by_earlier_version_settles_after_one_more_export(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    library = _library()
    with contextlib.closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO synced_assets VALUES (?, ?, ?, ?, ?)", (UNSELECTED, -1.0, "", "[]", 1.0)
        )
    assert _next_skip_list(monkeypatch, cfg, store, library) == []
    _export_transfer_prune(cfg, store, library)
    assert UNSELECTED in _next_skip_list(monkeypatch, cfg, store, library)


def test_snapshot_lists_every_burst_frame_once_with_the_same_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = [
        *_burst(
            _Photo(SELECTED.lower(), "IMG_0001.HEIC", keywords=["key"]),
            _Photo(SELECTED_2.lower(), "IMG_0002.HEIC", favorite=True),
            _Photo(
                UNSELECTED.lower(),
                "IMG_0003.HEIC",
                selected=False,
                date_modified=T1,
                hidden=True,
                persons=["_UNKNOWN_", "Avery Example"],
                album_info=[_AlbumInfo("A1", "Best", ["Bursts"])],
            ),
            _Photo(UNSELECTED_2.lower(), "IMG_0004.HEIC", selected=False, intrash=True),
        ),
        _Photo(ORDINARY.lower(), "IMG_0005.HEIC", albums=["Trip"]),
    ]
    # Pairs keep repeated keys visible; a plain `json.loads` would silently collapse them.
    stdout = _snapshot_stdout(monkeypatch, library)
    pairs = json.loads(stdout, object_pairs_hook=list)
    assert [uid for uid, _ in pairs] == [SELECTED, SELECTED_2, UNSELECTED, UNSELECTED_2, ORDINARY]
    rows = json.loads(stdout)
    assert all(set(row) == SNAPSHOT_FIELDS for row in rows.values())
    # Each row describes its own frame, not the selected frame it was reached through.
    assert rows[UNSELECTED] == {
        "uuid": UNSELECTED,
        "original_filename": "IMG_0003.HEIC",
        "date": T0.isoformat(),
        "albums": ["Bursts/Best"],
        "album_paths": [["Bursts", "Best"]],
        "keywords": [],
        "favorite": False,
        "mod_ts": T1.timestamp(),
        "user_albums": [{"id": "A1", "folders": ["Bursts"], "title": "Best", "shared": False}],
        "hidden": True,
        "persons": ["Avery Example"],
        "shared_library": None,
    }
    assert rows[SELECTED]["persons"] == []
    assert rows[SELECTED]["user_albums"] == []
    assert rows[SELECTED]["hidden"] is False
    assert rows[SELECTED]["keywords"] == ["key"]
    assert rows[SELECTED_2]["favorite"] is True
    assert rows[ORDINARY]["albums"] == ["Trip"]


@pytest.mark.parametrize("burst_photos", [None, [_Photo("")]])
def test_snapshot_survives_partial_burst_records(
    monkeypatch: pytest.MonkeyPatch, burst_photos: list[_Photo] | None
) -> None:
    class _Partial(_Photo):
        @property
        def burst(self) -> bool:
            return True

        @property
        def burst_photos(self) -> list[_Photo] | None:  # type: ignore[override]
            return burst_photos

    library: list[_Photo] = [_Partial(SELECTED)]
    rows = json.loads(_snapshot_stdout(monkeypatch, library))
    assert list(rows) == [SELECTED]


def test_frames_new_to_the_snapshot_add_no_tombstones_or_operations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_dir = tmp_path.resolve() / "state"
    library = _library()
    for photo in library:
        photo.albums = ["Immich/Trips"]
        photo.keywords = ["immich:trip"]
    after = _write_snapshot(monkeypatch, state_dir, library)
    before = {uid: item for uid, item in after.items() if uid != UNSELECTED}
    ledger = ProvenanceLedger(state_dir)
    ledger.reconcile_snapshot_confirmation(before, watermark=1.0, now_ts=1.0)

    added, quarantined = ledger.reconcile_snapshot_confirmation(after, watermark=2.0, now_ts=2.0)

    assert (added, quarantined) == (0, set())
    assert ledger.load_tombstones() == set()
    assert ledger.read_entries() == []
    records = [
        {
            "uuid": uid,
            "asset_id": uid,
            "albums": ["Immich/Trips"],
            "keywords": ["immich:trip"],
            "favorite": False,
        }
        for uid in (SELECTED, UNSELECTED, ORDINARY)
    ]
    assert UNSELECTED in after
    assert reconcile_operations(records, ledger=ledger, snapshot=after) == []


def _reconcile_and_skip(
    root: Path, snapshots: list[str]
) -> tuple[list[tuple[int, set[str]]], dict[str, str]]:
    """Confirm each snapshot in turn; return the results and the written state files."""
    cfg = _cfg(root)
    store = SyncStateStore(cfg.state_dir)
    ledger = ProvenanceLedger(cfg.state_dir)
    with contextlib.closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.executemany(
            "INSERT INTO synced_assets VALUES (?, ?, ?, ?, ?)",
            [
                (uid, T0.timestamp(), asset_signature(name, T0.isoformat()), "[]", 1.0)
                for uid, name in ((SELECTED, "IMG_0001.HEIC"), (ORDINARY, "changed.HEIC"))
            ],
        )
    ledger.append_entries(
        [
            LedgerEntry(
                uuid=SELECTED,
                op_hash="h1",
                status="pending_sqlite_visibility",
                timestamp=1.0,
                albums_added=("Immich/Trips",),
            )
        ]
    )
    results = []
    for step, text in enumerate(snapshots, start=1):
        (cfg.state_dir / SNAPSHOT_FILE).write_text(text, encoding="utf-8")
        results.append(
            ledger.reconcile_snapshot_confirmation(
                _load_snapshot_file(cfg.state_dir), watermark=float(step), now_ts=float(step)
            )
        )
        store.write_skip_and_problem_files(
            current_signatures=load_current_signatures(cfg.state_dir)
        )
    names = (
        "confirmed_snapshot.json",
        "tombstones.json",
        "bridge_writes.jsonl",
        SKIP_UUIDS_FILE,
    )
    return results, {name: (cfg.state_dir / name).read_text(encoding="utf-8") for name in names}


def test_new_snapshot_fields_do_not_change_confirmation_or_the_skip_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    library = _library()
    library[0].albums = ["Immich/Trips"]
    library[0].album_info = [_AlbumInfo("A1", "Immich/Trips")]
    library[0].hidden = True
    library[0].persons = ["Avery Example"]
    present = _snapshot_stdout(monkeypatch, library)
    library[0].albums, library[0].album_info = [], []
    gone = _snapshot_stdout(monkeypatch, library)

    def _old(text: str) -> str:
        rows = json.loads(text)
        for row in rows.values():
            del row["user_albums"], row["hidden"], row["persons"], row["shared_library"]
        return json.dumps(rows, sort_keys=True)

    root = tmp_path.resolve()
    expected = _reconcile_and_skip(root / "old", [_old(present), _old(gone)])
    results, files = expected
    # The album was confirmed and then removed by the user, so there is something to compare.
    assert results == [(0, set()), (1, set())]
    assert "Immich/Trips" in files["tombstones.json"]
    assert files[SKIP_UUIDS_FILE].split() == [SELECTED]
    assert "user_albums" not in files["confirmed_snapshot.json"]
    assert _reconcile_and_skip(root / "new", [present, gone]) == expected
    # Upgrading between two snapshots gives the same result too.
    assert _reconcile_and_skip(root / "upgrade", [_old(present), gone]) == expected
