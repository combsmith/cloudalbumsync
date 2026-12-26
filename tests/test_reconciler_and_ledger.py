from __future__ import annotations

import unicodedata
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from cloudalbumsync.immich import ExportDbPathIndex, ImmichClient
from cloudalbumsync.ledger import ADD_INTENTS_FILE, MISSING_STATE_FILE, ProvenanceLedger
from cloudalbumsync.models import LedgerEntry, PhotoSnapshotItem, WritebackOperation
from cloudalbumsync.reconciler import (
    compute_op_hash,
    entry_write_keys,
    reconcile_operations,
    split_operation,
)

U1 = "11111111-1111-4111-8111-111111111111"
U2 = "22222222-2222-4222-8222-222222222222"


def test_nfd_vs_nfc_path_matching_and_uuid_crosscheck() -> None:
    nfd_name = unicodedata.normalize("NFD", "2026/12/Cafe\u0301_11111111.heic")
    nfc_orig = "/usr/src/app/external/photos/" + unicodedata.normalize(
        "NFC", "2026/12/Caf\u00e9_11111111.heic"
    )
    index = ExportDbPathIndex({nfd_name: U1})
    assert index.resolve(nfc_orig, "/usr/src/app/external/photos") == U1

    mismatched_uuid = "/usr/src/app/external/photos/2026/12/Caf\u00e9_99999999.heic"
    mismatch_idx = ExportDbPathIndex({"2026/12/Caf\u00e9_99999999.heic": U1})
    assert mismatch_idx.resolve(mismatched_uuid, "/usr/src/app/external/photos") is None


def test_immich_client_retries_and_match_rate() -> None:
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/albums":
            attempts["n"] += 1
            if attempts["n"] == 1:
                return httpx.Response(503)
            return httpx.Response(200, json=[{"id": "a1", "albumName": "Immich/Trips"}])
        if request.url.path == "/api/search/metadata":
            return httpx.Response(
                200,
                json={"assets": {"items": [{"originalPath": "/ext/2026/IMG_0001_11111111.heic"}]}},
            )
        return httpx.Response(404)

    index = ExportDbPathIndex({"2026/IMG_0001_11111111.heic": U1})
    with ImmichClient(
        "https://immich.example.invalid", "tok_test", transport=httpx.MockTransport(handler)
    ) as client:
        assert len(client.list_albums()) == 1
        assert attempts["n"] == 2
        assert client.probe_sample_match_rate(index, "/ext") == 1.0


def test_two_phase_confirmation_prevents_phantom_tombstones_and_loops(tmp_path: Path) -> None:
    ledger = ProvenanceLedger(tmp_path.resolve() / "state", protected_albums=("Immich/Keep",))
    # Write is pending in JXA, NOT yet flushed to Photos.sqlite.
    ledger.append_entries(
        [
            LedgerEntry(
                uuid=U1,
                op_hash="hash1",
                status="pending_sqlite_visibility",
                timestamp=10.0,
                albums_added=("Immich/Trips",),
                album_ids={"Immich/Trips": "ALB-1"},
                keywords_added=("immich:trip",),
                favorite=True,
                watermark=1.0,
            )
        ]
    )
    # Snapshot 1 at watermark 1.0 still lacks write -> NO phantom tombstone!
    added, quarantined = ledger.reconcile_snapshot_confirmation({}, watermark=1.0, now_ts=12.0)
    assert added == 0
    assert quarantined == set()
    assert ledger.load_tombstones() == set()

    # Snapshot 2 sees the write -> promotes to confirmed_in_sqlite.
    seen = {
        U1: PhotoSnapshotItem(
            uuid=U1,
            original_filename="IMG_0001.heic",
            date="2026-12-23",
            albums=("Immich/Trips",),
            keywords=("immich:trip",),
            favorite=True,
        )
    }
    added, quarantined = ledger.reconcile_snapshot_confirmation(seen, watermark=2.0, now_ts=20.0)
    assert added == 0
    assert quarantined == set()
    assert ledger.read_entries()[-1].status == "confirmed_in_sqlite"

    # Snapshot 3: user deletes Immich/Trips in Apple Photos -> NOW tombstone is recorded!
    after_user_del = {
        U1: PhotoSnapshotItem(
            uuid=U1,
            original_filename="IMG_0001.heic",
            date="2026-12-23",
            albums=(),
            keywords=("immich:trip",),
            favorite=True,
        )
    }
    added, _ = ledger.reconcile_snapshot_confirmation(after_user_del, watermark=3.0, now_ts=30.0)
    assert added == 1
    assert (U1, "album", "Immich/Trips") in ledger.load_tombstones()

    # Reconciler respects tombstone and never re-adds Immich/Trips.
    ops = reconcile_operations(
        [{"uuid": U1, "albums": ["Immich/Trips", "Immich/Keep"], "keywords": ["immich:trip"]}],
        ledger=ledger,
        snapshot=after_user_del,
    )
    assert ops == []


def test_unwritable_pending_write_quarantined_after_two_watermarks(tmp_path: Path) -> None:
    ledger = ProvenanceLedger(tmp_path.resolve() / "state")
    ledger.append_entries(
        [
            LedgerEntry(
                uuid=U2,
                op_hash="h_unw",
                status="pending_sqlite_visibility",
                timestamp=1.0,
                albums_added=("Immich/ReadOnly",),
                watermark=1.0,
            )
        ]
    )
    _, q1 = ledger.reconcile_snapshot_confirmation({}, watermark=2.0, now_ts=10.0)
    assert q1 == set()
    _, q2 = ledger.reconcile_snapshot_confirmation({}, watermark=3.0, now_ts=20.0)
    assert f"{U2}:h_unw" in q2


def test_multi_asset_merge_uses_updated_at_and_media_priority(tmp_path: Path) -> None:
    ledger = ProvenanceLedger(tmp_path.resolve() / "state")
    records = [
        {
            "uuid": U1,
            "asset_id": "a_mov",
            "originalPath": "/ext/2026/IMG_0001.MOV",
            "updatedAt": "2026-12-23T12:00:00Z",
            "favorite": False,
            "albums": ["Immich/Live"],
        },
        {
            "uuid": U1,
            "asset_id": "a_heic",
            "originalPath": "/ext/2026/IMG_0001_edited.HEIC",
            "updatedAt": "2026-12-23T12:00:00Z",
            "favorite": True,
            "albums": ["Immich/Trips"],
            "keywords": ["immich:sun", "user:ignore"],
        },
    ]
    ops = reconcile_operations(records, ledger=ledger, snapshot={})
    assert len(ops) == 1
    assert ops[0].favorite is True
    assert ops[0].albums_to_add == ("Immich/Live", "Immich/Trips")
    assert ops[0].keywords_to_add == ("immich:sun",)


def test_op_hash_distinguishes_plus_in_album_names() -> None:
    from cloudalbumsync.reconciler import compute_op_hash

    def digest(albums: tuple[str, ...]) -> str:
        return compute_op_hash(
            albums_to_add=albums, albums_to_remove=(), keywords_to_add=(), favorite=None
        )

    assert digest(("Immich/A", "Immich/B")) != digest(("Immich/A+Immich/B",))


def _snap(uid: str, albums: tuple[str, ...]) -> PhotoSnapshotItem:
    return PhotoSnapshotItem(
        uuid=uid,
        original_filename="IMG_0001.heic",
        date="2026-12-23",
        albums=albums,
        keywords=(),
        favorite=False,
    )


@pytest.mark.parametrize(
    ("album", "folder_on", "folder_off"),
    [
        ("Immich/Travel/2026-Alps", True, True),
        ("Immich/Trips", True, True),
        ("Immich/Keep", False, False),  # full path protected
        ("Immich/Keep/Sub", False, True),  # parent path protected
        ("Immich/Family/Private", False, True),  # leaf title protected
        ("Immich/Private", False, True),  # leaf title protected (single folder)
        ("Immich", False, False),  # parent of managed paths but no managed prefix
        ("Travel/Immich/2026-Alps", False, False),  # no managed prefix on full path
        ("", False, False),
        (unicodedata.normalize("NFD", "Immich/Caf\u00e9/Keep\u00e9"), False, True),
    ],
)
def test_is_managed_album_folder_aware_mode(
    tmp_path: Path, album: str, folder_on: bool, folder_off: bool
) -> None:
    protected = (
        "Immich/Keep",
        "Private",
        unicodedata.normalize("NFC", "Keep\u00e9"),
    )
    on = ProvenanceLedger(tmp_path / "on", protected_albums=protected, folder_albums=True)
    off = ProvenanceLedger(tmp_path / "off", protected_albums=protected)
    assert off.folder_albums is False
    assert on.is_managed_album(album) is folder_on
    assert off.is_managed_album(album) is folder_off


def test_is_managed_album_folder_mode_protects_parent_for_can_remove(tmp_path: Path) -> None:
    ledger = ProvenanceLedger(
        tmp_path / "state", protected_albums=("Immich/Travel",), folder_albums=True
    )
    ledger.append_entries(
        [
            LedgerEntry(
                uuid=U1,
                op_hash="h1",
                status="confirmed_in_sqlite",
                timestamp=1.0,
                albums_added=("Immich/Travel/2026-Alps", "Immich/Other/2026-Alps"),
            )
        ]
    )
    assert ledger.can_remove_album(U1, "Immich/Travel/2026-Alps") is False
    assert ledger.can_remove_album(U1, "Immich/Other/2026-Alps") is True


def test_foldered_write_confirmed_via_joined_snapshot_path(tmp_path: Path) -> None:
    ledger = ProvenanceLedger(tmp_path / "state")
    ledger.append_entries(
        [
            LedgerEntry(
                uuid=U1,
                op_hash="h_alps",
                status="pending_sqlite_visibility",
                timestamp=1.0,
                albums_added=("Immich/Travel/2026-Alps",),
                watermark=1.0,
            )
        ]
    )
    snap = {U1: _snap(U1, ("2026-Alps", "Immich/Travel/2026-Alps"))}
    added, quarantined = ledger.reconcile_snapshot_confirmation(snap, watermark=2.0, now_ts=5.0)
    assert (added, quarantined) == (0, set())
    assert ledger.read_entries()[-1].status == "confirmed_in_sqlite"


@pytest.mark.parametrize("folder_albums", [False, True])
def test_upgrade_snapshot_with_joined_paths_creates_zero_tombstones(
    tmp_path: Path, folder_albums: bool
) -> None:
    ledger = ProvenanceLedger(tmp_path / "state", folder_albums=folder_albums)
    # Pre-upgrade snapshot: plain titles only, including a user's own prefixed album that
    # already sits in a Photos folder `Personal`.
    before = {
        U1: _snap(U1, ("Immich/Mine", "Immich/Trips")),
        U2: _snap(U2, ("2026-Alps",)),
    }
    assert ledger.reconcile_snapshot_confirmation(before, watermark=1.0, now_ts=1.0)[0] == 0
    # First post-upgrade snapshot adds joined paths without dropping plain titles.
    after = {
        U1: _snap(U1, ("Immich/Mine", "Immich/Trips", "Personal/Immich/Mine")),
        U2: _snap(U2, ("2026-Alps", "Immich/Travel/2026-Alps")),
    }
    added, _ = ledger.reconcile_snapshot_confirmation(after, watermark=2.0, now_ts=2.0)
    assert added == 0
    assert ledger.load_tombstones() == set()
    # A later snapshot that is unchanged still records nothing.
    added, _ = ledger.reconcile_snapshot_confirmation(after, watermark=3.0, now_ts=3.0)
    assert added == 0
    assert ledger.load_tombstones() == set()


def test_nfd_readback_confirms_nfc_ledger_write_without_tombstone(tmp_path: Path) -> None:
    nfc_name = unicodedata.normalize("NFC", "Immich/Caf\u00e9/2026-Alps")
    nfd_name = unicodedata.normalize("NFD", nfc_name)
    assert nfc_name != nfd_name
    ledger = ProvenanceLedger(tmp_path / "state", folder_albums=True)
    ledger.append_entries(
        [
            LedgerEntry(
                uuid=U1,
                op_hash="h_cafe",
                status="pending_sqlite_visibility",
                timestamp=1.0,
                albums_added=(nfc_name,),
                watermark=1.0,
            )
        ]
    )
    nfd_snap = {U1: _snap(U1, ("2026-Alps", nfd_name))}
    added, quarantined = ledger.reconcile_snapshot_confirmation(nfd_snap, watermark=2.0, now_ts=2.0)
    assert (added, quarantined) == (0, set())
    last = ledger.read_entries()[-1]
    assert last.status == "confirmed_in_sqlite"
    # The ledger key is never rewritten to another spelling.
    assert last.albums_added == (nfc_name,)

    # Photos flipping spelling between snapshots is not a user deletion.
    nfc_snap = {U1: _snap(U1, ("2026-Alps", nfc_name))}
    added, _ = ledger.reconcile_snapshot_confirmation(nfc_snap, watermark=3.0, now_ts=3.0)
    assert added == 0
    # A real deletion of the foldered album still tombstones the snapshot's name.
    gone = {U1: _snap(U1, ())}
    added, _ = ledger.reconcile_snapshot_confirmation(gone, watermark=4.0, now_ts=4.0)
    assert added == 1
    assert (U1, "album", nfc_name) in ledger.load_tombstones()


def test_bridge_removal_marker_cleared_when_other_spelling_absent(tmp_path: Path) -> None:
    nfc_name = unicodedata.normalize("NFC", "Immich/Caf\u00e9")
    nfd_name = unicodedata.normalize("NFD", nfc_name)
    ledger = ProvenanceLedger(tmp_path / "state")
    ledger.record_bridge_removals([(U1, nfc_name)], now_ts=1.0)
    still_there = {U1: _snap(U1, (nfd_name,))}
    ledger.reconcile_snapshot_confirmation(still_there, watermark=2.0, now_ts=2.0)
    assert (U1, nfc_name) in ledger._load_bridge_removals()
    gone = {U1: _snap(U1, ())}
    added, _ = ledger.reconcile_snapshot_confirmation(gone, watermark=3.0, now_ts=3.0)
    assert added == 0
    assert ledger.load_tombstones() == set()
    assert ledger._load_bridge_removals() == {}


# --- Kept add intents (#59) ----------------------------------------------------------------------


def _intent(albums: tuple[str, ...], **kw: Any) -> LedgerEntry:
    return LedgerEntry(
        uuid=U1,
        op_hash="h_int",
        status="intent",
        timestamp=1.0,
        albums_added=albums,
        watermark=1.0,
        **kw,
    )


def test_kept_intent_records_only_the_visible_parts(tmp_path: Path) -> None:
    nfc_name = unicodedata.normalize("NFC", "Immich/Caf\u00e9")
    ledger = ProvenanceLedger(tmp_path / "state")
    ledger.record_add_intents(
        [
            _intent(
                (nfc_name, "Immich/Trips"),
                album_ids={nfc_name: "ID-1"},
                keywords_added=("immich:a", "immich:b"),
                favorite=True,
            )
        ]
    )
    snap = {
        U1: replace(_snap(U1, (unicodedata.normalize("NFD", nfc_name),)), keywords=("immich:b",))
    }
    # The snapshot the intent was planned from proves nothing.
    assert ledger.reconcile_snapshot_confirmation(snap, watermark=1.0, now_ts=2.0) == (0, set())
    assert ledger.read_entries() == []
    assert set(ledger.load_add_intents()) == {(U1, "h_int")}

    assert ledger.reconcile_snapshot_confirmation(snap, watermark=2.0, now_ts=3.0) == (0, set())
    assert ledger.read_entries() == [
        LedgerEntry(
            uuid=U1,
            op_hash="h_int",
            status="confirmed_in_sqlite",
            timestamp=3.0,
            albums_added=(nfc_name,),
            album_ids={nfc_name: "ID-1"},
            keywords_added=("immich:b",),
            favorite=None,
            watermark=2.0,
        )
    ]
    assert ledger.load_add_intents() == {}


def test_kept_intent_records_a_visible_favorite(tmp_path: Path) -> None:
    ledger = ProvenanceLedger(tmp_path / "state")
    ledger.record_add_intents([_intent((), favorite=True)])
    snap = {U1: replace(_snap(U1, ()), favorite=True)}
    ledger.reconcile_snapshot_confirmation(snap, watermark=2.0, now_ts=2.0)
    assert [(e.status, e.favorite) for e in ledger.read_entries()] == [
        ("confirmed_in_sqlite", True)
    ]


@pytest.mark.parametrize("asset_present", [True, False])
def test_invisible_intent_is_dropped_and_never_quarantined(
    tmp_path: Path, asset_present: bool
) -> None:
    ledger = ProvenanceLedger(tmp_path / "state")
    snap = {U1: _snap(U1, ())} if asset_present else {}
    record = {"uuid": U1, "albums": ["Immich/Trips"]}
    for watermark in (2.0, 3.0, 4.0, 5.0):
        ledger.record_add_intents([replace(_intent(("Immich/Trips",)), watermark=watermark - 1)])
        result = ledger.reconcile_snapshot_confirmation(snap, watermark=watermark, now_ts=2.0)
        assert result == (0, set())
        assert ledger.load_add_intents() == {}
        assert ledger.read_entries() == []
        # The rest can be planned again.
        assert len(reconcile_operations([record], ledger=ledger, snapshot=snap)) == 1


def test_intent_left_behind_by_a_recorded_success_is_dropped(tmp_path: Path) -> None:
    # `cas` was killed after the ledger row was written but before the intent was cleared.
    ledger = ProvenanceLedger(tmp_path / "state")
    intent = _intent(("Immich/Food", "Immich/Trips"))
    ledger.record_add_intents([intent])
    ledger.append_entries([replace(intent, status="pending_sqlite_visibility")])
    snap = {U1: _snap(U1, ("Immich/Trips",))}
    ledger.reconcile_snapshot_confirmation(snap, watermark=2.0, now_ts=2.0)
    assert ledger.load_add_intents() == {}
    latest = ledger.read_entries()[-1]
    assert (latest.status, latest.missed_cycles) == ("pending_sqlite_visibility", 1)
    assert latest.albums_added == ("Immich/Food", "Immich/Trips")


def test_state_without_intents_file_loads_and_stays_without_one(tmp_path: Path) -> None:
    ledger = ProvenanceLedger(tmp_path / "state")
    assert ledger.load_add_intents() == {}
    ledger.clear_add_intents({(U1, "h_int")})
    ledger.reconcile_snapshot_confirmation({U1: _snap(U1, ())}, watermark=2.0, now_ts=2.0)
    assert not (tmp_path / "state" / ADD_INTENTS_FILE).exists()


# --- One write per album, favorite and keyword set (#64) ----------------------------------------


def _hash(
    *albums: str, keywords: tuple[str, ...] = (), favorite: bool | None = None, remove: str = ""
) -> str:
    return compute_op_hash(
        albums_to_add=albums,
        albums_to_remove=(remove,) if remove else (),
        keywords_to_add=keywords,
        favorite=favorite,
    )


def test_split_operation_gives_every_field_its_own_hash() -> None:
    op = WritebackOperation(
        uuid=U1,
        op_hash="combined",
        albums_to_add=("Immich/A", "Immich/B"),
        albums_to_remove=("Immich/C",),
        album_ids_to_remove={"Immich/C": "ID-C"},
        keywords_to_add=("immich:x", "immich:y"),
        favorite=False,
        source_assets=("asset-1",),
    )
    writes = split_operation(op)
    assert [(w.op_hash, w.albums_to_add, w.favorite, w.keywords_to_add) for w in writes] == [
        (_hash("Immich/A"), ("Immich/A",), None, ()),
        (_hash("Immich/B"), ("Immich/B",), None, ()),
        (_hash(favorite=False), (), False, ()),
        (_hash(keywords=("immich:x", "immich:y")), (), None, ("immich:x", "immich:y")),
    ]
    assert len({w.op_hash for w in writes}) == 4
    for write in writes:
        assert (write.uuid, write.source_assets) == (U1, ("asset-1",))
        assert write.albums_to_remove == () and not write.album_ids_to_remove


def test_split_operation_keeps_the_hash_of_a_single_field_operation(tmp_path: Path) -> None:
    ledger = ProvenanceLedger(tmp_path.resolve() / "state")
    for fields in ({"albums": ["Immich/A"]}, {"keywords": ["immich:x"]}, {"favorite": True}):
        ops = reconcile_operations([{"uuid": U1, **fields}], ledger=ledger, snapshot={})
        assert split_operation(ops[0]) == ops


def test_split_operation_ignores_removals() -> None:
    removal = WritebackOperation(uuid=U1, op_hash="r", albums_to_remove=("Immich/C",))
    assert split_operation(removal) == []
    mixed = WritebackOperation(
        uuid=U1,
        op_hash=_hash("Immich/A", remove="Immich/C"),
        albums_to_add=("Immich/A",),
        albums_to_remove=("Immich/C",),
    )
    assert [w.op_hash for w in split_operation(mixed)] == [_hash("Immich/A")]


def test_entry_write_keys_cover_the_row_and_each_of_its_fields() -> None:
    # The hash of an old row can also cover a removal, so it is never one of its writes' hashes.
    entry = LedgerEntry(
        uuid=U1,
        op_hash="combined",
        status="pending_sqlite_visibility",
        timestamp=1.0,
        albums_added=("Immich/A",),
        favorite=True,
    )
    assert entry_write_keys(entry) == {
        (U1, "combined"),
        (U1, _hash("Immich/A")),
        (U1, _hash(favorite=True)),
    }


def test_missing_state_loads_old_and_new_format(tmp_path: Path) -> None:
    ledger = ProvenanceLedger(tmp_path.resolve() / "state")
    assert ledger.load_parked_writes() == {}
    raw = {U1.lower(): "h1", U2: ["h2", "h3"], "bad": 7, "empty": []}
    ledger.save_json_state(MISSING_STATE_FILE, raw)
    assert ledger.load_parked_writes() == {U1: {"h1"}, U2: {"h2", "h3"}}

    # One parked write keeps the old format, so an earlier version can still read it.
    ledger.save_parked_writes({U1: {"h1"}, U2: {"h3", "h2"}, "gone": set()})
    assert ledger.load_json_state(MISSING_STATE_FILE, {}) == {U1: "h1", U2: ["h2", "h3"]}

    ledger.save_json_state(MISSING_STATE_FILE, ["not a mapping"])
    assert ledger.load_parked_writes() == {}


def test_parked_writes_are_dropped_when_their_asset_reappears(tmp_path: Path) -> None:
    ledger = ProvenanceLedger(tmp_path.resolve() / "state")
    ledger.save_parked_writes({U1: {"h1", "h2"}, U2: {"h3", "h4"}})
    ledger.reconcile_snapshot_confirmation({U1: _snap(U1, ())}, watermark=1.0, now_ts=1.0)
    assert ledger.load_parked_writes() == {U2: {"h3", "h4"}}
