from __future__ import annotations

import unicodedata
from pathlib import Path

import httpx

from cloudalbumsync.immich import ExportDbPathIndex, ImmichClient
from cloudalbumsync.ledger import ProvenanceLedger
from cloudalbumsync.models import LedgerEntry, PhotoSnapshotItem
from cloudalbumsync.reconciler import reconcile_operations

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
