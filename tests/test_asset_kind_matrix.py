"""How each special kind of photo moves through export, matching and write-back (#82).

Skip list = `sync_db` and `transfer`; path index = `immich.ExportDbPathIndex`; reconciler =
`reconciler` and `ledger`. The letters name the tests listed below the table.

| Kind             | Skip list | Path index | Reconciler |
| ---------------- | --------- | ---------- | ---------- |
| Shared Library   | A         | B          | F          |
| Hidden           | A         | B          | F          |
| Recently deleted | E         | E          | E          |
| Burst            | A         | B          | G          |
| Live Photo       | A, C      | B          | D, H       |
| RAW+JPEG         | A, C      | B          | D, H       |

A: test_synced_photo_is_skipped_until_it_changes
B: test_every_file_resolves_to_the_uuid_it_was_exported_for
C: test_photo_is_synced_only_after_all_its_files_were_transferred
D: test_files_of_one_photo_give_one_merged_write_back
E: test_deleted_then_restored_photo_keeps_its_write_back
F: test_shared_library_and_hidden_photos_are_treated_like_any_other
G: test_burst_frames_get_separate_write_backs
H: test_album_removal_waits_until_no_file_is_in_the_album and
   test_album_removal_request_for_one_file_keeps_the_other_files_album (known defect, xfail)

Every pair applies. The snapshot notes library scope and hidden state, but none of these steps use
them. `cas` never reads trashed state: `db.photos()` leaves out trashed photos directly, but trashed
burst frames can reach the snapshot via `burst_photos` on a selected sibling. The stub `osxphotos`
module boundary is tested here. More burst cases are in `test_burst_frames.py`.

iCloud Shared Library (photos in a library shared by several people) is not the same as iCloud
Shared Albums (albums that people subscribe to). Shared Albums are not an asset kind; they are
covered by `test_unmanaged_shared_album_missing_from_snapshot_*`, because osxphotos cannot read
them on macOS 26 (osxphotos#2003).
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cloudalbumsync.immich import ExportDbPathIndex
from cloudalbumsync.ledger import MISSING_STATE_FILE, ProvenanceLedger
from cloudalbumsync.models import AppConfig, LedgerEntry, PhotoSnapshotItem, WritebackOperation
from cloudalbumsync.photos_jxa import apply_jxa_batches
from cloudalbumsync.reconciler import reconcile_operations, split_operation
from cloudalbumsync.spool import record_export_signatures
from cloudalbumsync.sync_db import SKIP_UUIDS_FILE, SyncStateStore, load_current_signatures
from cloudalbumsync.transfer import capture_spool_manifest, run_transfer
from tests.test_burst_frames import (
    LIB_UUID,
    T0,
    T1,
    _burst,
    _cfg,
    _next_skip_list,
    _Photo,
    _write_snapshot,
)

ORDINARY = "11111111-1111-4111-8111-11111111111A"
SPECIAL = "22222222-2222-4222-8222-22222222222B"
SIBLING = "33333333-3333-4333-8333-33333333333C"
EXTERNAL_ROOT = "/ext"
TRIPS = "Immich/Trips"
PETS = "Immich/Pets"
SHARED_ALBUM = "Family Stream"


@dataclass
class _KindPhoto(_Photo):
    """Adds state that osxphotos knows about and `PhotoSnapshotItem` must not depend on."""

    shared_library: bool = False


@dataclass(frozen=True)
class _Kind:
    """One photo kind: its Photos library and the files osxphotos exports for each UUID."""

    library: list[_Photo]
    files: dict[str, str]


def _media(uid: str, *suffixes: str) -> dict[str, str]:
    return {f"2026/IMG_0001_{uid[:8]}{suffix}": uid for suffix in suffixes}


LIVE_FILES = _media(SPECIAL, ".heic", ".mov", ".heic.xmp")
RAW_FILES = _media(SPECIAL, ".jpeg", ".dng", ".jpeg.xmp")
MULTI_FILE = {"live_photo": LIVE_FILES, "raw_jpeg": RAW_FILES}
# The media files are separate Immich assets; the sidecar is not an asset.
MULTI_MEDIA = {
    name: [rel for rel in files if not rel.endswith(".xmp")] for name, files in MULTI_FILE.items()
}


def _kind(name: str) -> _Kind:
    """Build a fresh library, because tests change its photos."""
    single = _media(SPECIAL, ".heic", ".heic.xmp")
    if name == "shared_library":
        return _Kind([_KindPhoto(SPECIAL, shared_library=True)], single)
    if name == "hidden":
        return _Kind([_KindPhoto(SPECIAL, hidden=True)], single)
    if name == "burst":
        # SPECIAL is the frame that `db.photos()` leaves out.
        frames = _burst(_Photo(SIBLING), _Photo(SPECIAL, selected=False))
        return _Kind(frames, single | _media(SIBLING, ".heic"))
    return _Kind([_Photo(SPECIAL)], MULTI_FILE[name])


KINDS = ("shared_library", "hidden", "burst", "live_photo", "raw_jpeg")


def _write_export_db(cfg: AppConfig, files: dict[str, str]) -> None:
    with contextlib.closing(sqlite3.connect(cfg.state_dir / "export.db")) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS export_data (uuid TEXT, filepath TEXT)")
        conn.execute("DELETE FROM export_data")
        conn.executemany(
            "INSERT INTO export_data VALUES (?, ?)",
            [(uid, str(cfg.spool.dir / rel)) for rel, uid in files.items()],
        )


def _export(cfg: AppConfig, files: dict[str, str], *, in_spool: Iterable[str]) -> None:
    """Record all `files` in export.db, but write only `in_spool` to the spool."""
    before = capture_spool_manifest(cfg.spool.dir)
    _write_export_db(cfg, files)
    for rel in in_spool:
        path = cfg.spool.dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(rel.encode())
    record_export_signatures(
        cfg.state_dir,
        cfg.spool.dir,
        pre_manifest=before,
        pre_signatures=load_current_signatures(cfg.state_dir),
    )


def _transfer(cfg: AppConfig, store: SyncStateStore) -> list[str]:
    """Run the real transfer and prune against a healthy fake NAS; return the skip list."""

    def nas(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        # Everything succeeds, except that the library marker does not exist yet.
        returncode = 1 if cmd[-1].startswith("cat ") else 0
        return subprocess.CompletedProcess(args=cmd, returncode=returncode, stdout="", stderr="")

    with patch(
        "cloudalbumsync.transfer.resolve_trusted_binary", side_effect=lambda n: f"/usr/bin/{n}"
    ):
        run_transfer(cfg, store, library_uuid=LIB_UUID, runner=nas, sleeper=lambda _: None)
    return (cfg.state_dir / SKIP_UUIDS_FILE).read_text(encoding="utf-8").split()


def _index(cfg: AppConfig) -> ExportDbPathIndex:
    return ExportDbPathIndex.from_export_db(cfg.state_dir / "export.db", cfg.spool.dir)


def _record(
    index: ExportDbPathIndex, rel: str, *, albums: Iterable[str] = (), keywords: Iterable[str] = ()
) -> dict[str, Any]:
    """Immich asset for one file, matched to its Apple UUID by the real path index."""
    original_path = f"{EXTERNAL_ROOT}/{rel}"
    uid = index.resolve(original_path, EXTERNAL_ROOT)
    assert uid is not None
    return {
        "uuid": uid,
        "asset_id": rel,
        "originalPath": original_path,
        "updatedAt": "2026-12-23",
        "albums": list(albums),
        "keywords": list(keywords),
        "favorite": False,
    }


def _row(uid: str, *albums: str) -> dict[str, PhotoSnapshotItem]:
    return {uid: PhotoSnapshotItem(uid, "IMG_0001.HEIC", T0.isoformat(), albums=albums)}


def _ledger_with_write(cfg: AppConfig, uid: str, *albums: str) -> ProvenanceLedger:
    ledger = ProvenanceLedger(cfg.state_dir)
    ledger.append_entries(
        [
            LedgerEntry(
                uuid=uid,
                op_hash="earlier-write",
                status="confirmed_in_sqlite",
                timestamp=1.0,
                albums_added=albums,
                album_ids={album: f"ID-{album}" for album in albums},
            )
        ]
    )
    return ledger


class _FakePhotosApp:
    """Answers the JXA batch: `ok` for UUIDs Photos can find, `missing` for the others."""

    def __init__(self, present: set[str]) -> None:
        self.present = present
        self.sent: list[dict[str, Any]] = []

    def __call__(self, cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        batch = json.loads(Path(cmd[-1]).read_text(encoding="utf-8"))
        self.sent.extend(batch)
        rows = [
            {
                "uuid": op["uuid"],
                "op_hash": op["op_hash"],
                "status": "ok" if op["uuid"] in self.present else "missing",
                "album_ids": {},
            }
            for op in batch
        ]
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(rows), stderr="")

    def apply(
        self, ops: list[WritebackOperation], cfg: AppConfig, ledger: ProvenanceLedger
    ) -> tuple[int, int]:
        with patch(
            "cloudalbumsync.photos_jxa.resolve_trusted_binary",
            side_effect=lambda n: f"/usr/bin/{n}",
        ):
            return apply_jxa_batches(ops, config=cfg, ledger=ledger, runner=self)


# --- Every kind that stays in the snapshot ---


@pytest.mark.parametrize("name", KINDS)
def test_synced_photo_is_skipped_until_it_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    cfg = _cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    kind = _kind(name)
    _write_snapshot(monkeypatch, cfg.state_dir, kind.library)
    _export(cfg, kind.files, in_spool=kind.files)

    everything = sorted(set(kind.files.values()))
    assert _transfer(cfg, store) == everything
    assert capture_spool_manifest(cfg.spool.dir) == {}
    assert _next_skip_list(monkeypatch, cfg, store, kind.library) == everything

    photo = next(p for p in kind.library if p.uuid == SPECIAL)
    photo.date_modified = T1
    unchanged = [uid for uid in everything if uid != SPECIAL]
    assert _next_skip_list(monkeypatch, cfg, store, kind.library) == unchanged


@pytest.mark.parametrize("name", KINDS)
def test_every_file_resolves_to_the_uuid_it_was_exported_for(tmp_path: Path, name: str) -> None:
    cfg = _cfg(tmp_path.resolve())
    files = _kind(name).files
    _write_export_db(cfg, files)
    index = _index(cfg)
    resolved = {rel: index.resolve(f"{EXTERNAL_ROOT}/{rel}", EXTERNAL_ROOT) for rel in files}
    assert resolved == files


# --- Live Photo and RAW+JPEG: several files, one photo ---


@pytest.mark.parametrize("name", MULTI_FILE)
def test_files_of_one_photo_give_one_merged_write_back(tmp_path: Path, name: str) -> None:
    cfg = _cfg(tmp_path.resolve())
    _write_export_db(cfg, MULTI_FILE[name])
    index = _index(cfg)
    first, second = MULTI_MEDIA[name]
    records = [
        _record(index, first, albums=[TRIPS], keywords=["immich:beach"]),
        _record(index, second, albums=[PETS, TRIPS], keywords=["immich:dog"]),
    ]
    ledger = ProvenanceLedger(cfg.state_dir)

    ops = reconcile_operations(records, ledger=ledger, snapshot=_row(SPECIAL))

    assert [op.uuid for op in ops] == [SPECIAL]
    assert ops[0].albums_to_add == (PETS, TRIPS)
    assert ops[0].keywords_to_add == ("immich:beach", "immich:dog")
    assert ops[0].albums_to_remove == ()
    assert ops[0].source_assets == tuple(sorted((first, second)))
    # The order in which Immich lists the files must not change the operation.
    assert reconcile_operations(records[::-1], ledger=ledger, snapshot=_row(SPECIAL)) == ops


@pytest.mark.parametrize(
    ("name", "late"), [(name, rel) for name, files in MULTI_FILE.items() for rel in files]
)
def test_photo_is_synced_only_after_all_its_files_were_transferred(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, late: str
) -> None:
    cfg = _cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    files = MULTI_FILE[name]
    early = set(files) - {late}
    _write_snapshot(monkeypatch, cfg.state_dir, _kind(name).library)

    _export(cfg, files, in_spool=early)
    assert _transfer(cfg, store) == []
    assert store.list_synced() == {}
    assert set(capture_spool_manifest(cfg.spool.dir)) == early

    _export(cfg, files, in_spool=[late])
    assert _transfer(cfg, store) == [SPECIAL]
    assert store.list_synced()[SPECIAL].exported_relpaths == tuple(sorted(files))
    assert capture_spool_manifest(cfg.spool.dir) == {}


@pytest.mark.parametrize("still_in_album", [(0, 1), (0,), (1,), ()])
@pytest.mark.parametrize("name", MULTI_FILE)
def test_album_removal_waits_until_no_file_is_in_the_album(
    tmp_path: Path, name: str, still_in_album: tuple[int, ...]
) -> None:
    cfg = _cfg(tmp_path.resolve())
    _write_export_db(cfg, MULTI_FILE[name])
    index = _index(cfg)
    ledger = _ledger_with_write(cfg, SPECIAL, TRIPS)
    records = [
        _record(index, rel, albums=[TRIPS] if pos in still_in_album else [])
        for pos, rel in enumerate(MULTI_MEDIA[name])
    ]

    ops = reconcile_operations(records, ledger=ledger, snapshot=_row(SPECIAL, TRIPS))

    if still_in_album:
        assert ops == []
    else:
        assert [(op.uuid, op.albums_to_remove) for op in ops] == [(SPECIAL, (TRIPS,))]
        assert dict(ops[0].album_ids_to_remove) == {TRIPS: f"ID-{TRIPS}"}


@pytest.mark.parametrize(
    "removal_first",
    [
        True,
        pytest.param(
            False,
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="a later `remove_albums` on one file's queue record wins over another file "
                "of the same photo that is still in the album, so a removal is planned "
                "(#82, AC 3)",
            ),
        ),
    ],
)
@pytest.mark.parametrize("name", MULTI_FILE)
def test_album_removal_request_for_one_file_keeps_the_other_files_album(
    tmp_path: Path, name: str, removal_first: bool
) -> None:
    cfg = _cfg(tmp_path.resolve())
    _write_export_db(cfg, MULTI_FILE[name])
    index = _index(cfg)
    ledger = _ledger_with_write(cfg, SPECIAL, TRIPS)
    first, second = MULTI_MEDIA[name]
    # Only `jsonl_queue` records can carry `remove_albums`.
    removed = _record(index, first) | {"remove_albums": [TRIPS]}
    kept = _record(index, second, albums=[TRIPS])
    records = [removed, kept] if removal_first else [kept, removed]

    ops = reconcile_operations(records, ledger=ledger, snapshot=_row(SPECIAL, TRIPS))

    assert [op.albums_to_remove for op in ops if op.albums_to_remove] == []


# --- Recently deleted ---


def test_deleted_then_restored_photo_keeps_its_write_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    ledger = ProvenanceLedger(cfg.state_dir)
    photo = _Photo(SPECIAL, albums=[TRIPS], keywords=["immich:beach"])
    library = [_Photo(ORDINARY), photo]
    files = _media(ORDINARY, ".heic") | _media(SPECIAL, ".heic")
    snapshot = _write_snapshot(monkeypatch, cfg.state_dir, library)
    _export(cfg, files, in_spool=files)
    assert _transfer(cfg, store) == [ORDINARY, SPECIAL]
    ledger.reconcile_snapshot_confirmation(snapshot, watermark=1.0, now_ts=1.0)

    # Deleted: the photo leaves the snapshot, but its file stays on the NAS and in Immich.
    photo.intrash = True
    assert _next_skip_list(monkeypatch, cfg, store, library) == [ORDINARY]
    snapshot = _write_snapshot(monkeypatch, cfg.state_dir, library)
    assert SPECIAL not in snapshot
    assert ledger.reconcile_snapshot_confirmation(snapshot, watermark=2.0, now_ts=2.0) == (0, set())
    # Without a favorite value, the operation hash is the same before and after the restore, so only
    # clearing the parked entry can let the write-back through again.
    records = [
        _record(_index(cfg), rel, albums=[TRIPS], keywords=["immich:beach"]) | {"favorite": None}
        for rel, uid in files.items()
        if uid == SPECIAL
    ]
    app = _FakePhotosApp(present={ORDINARY})
    ops = reconcile_operations(records, ledger=ledger, snapshot=snapshot)
    assert app.apply(ops, cfg, ledger) == (0, 1)
    parked = ledger.load_parked_writes()
    assert parked == {SPECIAL: {write.op_hash for write in split_operation(ops[0])}}

    # Still deleted: the write-back stays parked and is not sent again.
    ledger.reconcile_snapshot_confirmation(snapshot, watermark=3.0, now_ts=3.0)
    assert app.apply(ops, cfg, ledger) == (0, 0)
    assert len(app.sent) == 2  # the album and the keyword

    # Restored without its album and keyword: this must not look like a removal by the user.
    photo.intrash = False
    photo.albums, photo.keywords = [], []
    app.present.add(SPECIAL)
    assert _next_skip_list(monkeypatch, cfg, store, library) == [ORDINARY, SPECIAL]
    snapshot = _write_snapshot(monkeypatch, cfg.state_dir, library)
    assert ledger.reconcile_snapshot_confirmation(snapshot, watermark=4.0, now_ts=4.0) == (0, set())
    assert ledger.load_tombstones() == set()
    retried = reconcile_operations(records, ledger=ledger, snapshot=snapshot)
    assert [(op.albums_to_add, op.keywords_to_add) for op in retried] == [
        ((TRIPS,), ("immich:beach",))
    ]
    assert {write.op_hash for write in split_operation(retried[0])} == parked[SPECIAL]
    assert app.apply(retried, cfg, ledger) == (1, 0)
    assert [op["uuid"] for op in app.sent] == [SPECIAL] * 4
    assert ledger.load_json_state(MISSING_STATE_FILE, {}) == {}


# --- Shared Library and hidden ---


def test_shared_library_and_hidden_photos_are_treated_like_any_other(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # This records current behaviour, not a decided policy. Whether `cas` should write to Shared
    # Library photos, where other people see the result, is an open question on epic #76.
    cfg = _cfg(tmp_path.resolve())
    library: list[_Photo] = [
        _KindPhoto(ORDINARY, albums=["Home"], keywords=["sea"]),
        _KindPhoto(SPECIAL, albums=["Home"], keywords=["sea"], shared_library=True),
        _KindPhoto(SIBLING, albums=["Home"], keywords=["sea"], hidden=True),
    ]
    uids = [p.uuid for p in library]
    snapshot = _write_snapshot(monkeypatch, cfg.state_dir, library)
    assert list(snapshot) == uids
    rows = [item.to_dict() | {"uuid": ""} for item in snapshot.values()]
    assert rows == [rows[0]] * 3

    files = {rel: uid for uid in uids for rel in _media(uid, ".heic")}
    _write_export_db(cfg, files)
    index = _index(cfg)
    records = [
        _record(index, rel, albums=[TRIPS], keywords=["immich:beach"]) | {"favorite": True}
        for rel in files
    ]
    ledger = ProvenanceLedger(cfg.state_dir)
    app = _FakePhotosApp(present=set(uids))
    ops = reconcile_operations(records, ledger=ledger, snapshot=snapshot)
    assert app.apply(ops, cfg, ledger) == (3, 0)
    assert [op["uuid"] for op in app.sent] == [uid for uid in uids for _ in range(3)]
    sent = [op | {"uuid": "", "source_assets": []} for op in app.sent]
    assert sent == sent[:3] * 3
    assert [(op["albums_to_add"], op["favorite"], op["keywords_to_add"]) for op in sent[:3]] == [
        ([TRIPS], None, []),
        ([], True, []),
        ([], None, ["immich:beach"]),
    ]


# --- Burst ---


def test_burst_frames_get_separate_write_backs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path.resolve())
    kind = _kind("burst")
    snapshot = _write_snapshot(monkeypatch, cfg.state_dir, kind.library)
    _write_export_db(cfg, kind.files)
    index = _index(cfg)
    wanted = {SPECIAL: TRIPS, SIBLING: PETS}
    records = [
        _record(index, rel, albums=[wanted[uid]])
        for rel, uid in kind.files.items()
        if not rel.endswith(".xmp")
    ]

    ops = reconcile_operations(records, ledger=ProvenanceLedger(cfg.state_dir), snapshot=snapshot)

    assert {op.uuid: op.albums_to_add for op in ops} == {SPECIAL: (TRIPS,), SIBLING: (PETS,)}


# --- iCloud Shared Albums (not Shared Library) ---


def test_unmanaged_shared_album_missing_from_snapshot_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path.resolve())
    photo = _Photo(SPECIAL, albums=[TRIPS, SHARED_ALBUM])
    _write_export_db(cfg, _media(SPECIAL, ".heic"))
    # Even a ledger row naming the shared album must not lead to its removal.
    ledger = _ledger_with_write(cfg, SPECIAL, TRIPS, SHARED_ALBUM)
    record = _record(_index(cfg), f"2026/IMG_0001_{SPECIAL[:8]}.heic", albums=[TRIPS])
    before = _write_snapshot(monkeypatch, cfg.state_dir, [photo])
    ledger.reconcile_snapshot_confirmation(before, watermark=1.0, now_ts=1.0)
    assert reconcile_operations([record], ledger=ledger, snapshot=before) == []

    photo.albums = [TRIPS]
    after = _write_snapshot(monkeypatch, cfg.state_dir, [photo])
    assert ledger.reconcile_snapshot_confirmation(after, watermark=2.0, now_ts=2.0) == (0, set())
    assert ledger.load_tombstones() == set()
    assert reconcile_operations([record], ledger=ledger, snapshot=after) == []

    # Control: the same disappearance of a managed album does create a tombstone.
    photo.albums = []
    managed_gone = _write_snapshot(monkeypatch, cfg.state_dir, [photo])
    ledger.reconcile_snapshot_confirmation(managed_gone, watermark=3.0, now_ts=3.0)
    assert ledger.load_tombstones() == {(SPECIAL, "album", TRIPS)}
