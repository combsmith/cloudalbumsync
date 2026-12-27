"""Favorite policy without a snapshot entry, and delta records from `jsonl_queue` pipelines."""

from __future__ import annotations

import json
import unicodedata
from pathlib import Path
from typing import Any, Literal

import pytest

from cloudalbumsync.immich import read_jsonl_queue
from cloudalbumsync.ledger import ProvenanceLedger
from cloudalbumsync.models import LedgerEntry, PhotoSnapshotItem, WritebackOperation
from cloudalbumsync.reconciler import has_valid_name_lists, reconcile_operations

U1 = "11111111-1111-4111-8111-111111111111"
U2 = "22222222-2222-4222-8222-222222222222"
TRIPS = "Immich/Trips"
PETS = "Immich/Pets"
KEEP = "Immich/Keep"


def _ledger(
    tmp_path: Path, *written: str, protected_albums: tuple[str, ...] = ()
) -> ProvenanceLedger:
    ledger = ProvenanceLedger(tmp_path.resolve() / "state", protected_albums=protected_albums)
    if written:
        ledger.append_entries(
            [
                LedgerEntry(
                    uuid=U1,
                    op_hash="h-1",
                    status="confirmed_in_sqlite",
                    timestamp=1.0,
                    albums_added=written,
                    album_ids={album: f"ID-{album}" for album in written},
                )
            ]
        )
    return ledger


def _snapshot(
    *albums: str, keywords: tuple[str, ...] = (), favorite: bool = False
) -> dict[str, PhotoSnapshotItem]:
    return {
        U1: PhotoSnapshotItem(
            uuid=U1,
            original_filename="IMG_0001.heic",
            date="2026-12-23",
            albums=albums,
            keywords=keywords,
            favorite=favorite,
        )
    }


def _plan(
    ledger: ProvenanceLedger,
    snapshot: dict[str, PhotoSnapshotItem],
    *deltas: dict[str, Any],
    **options: Any,
) -> list[WritebackOperation]:
    records = [{"uuid": U1, **delta} for delta in deltas]
    return reconcile_operations(records, ledger=ledger, snapshot=snapshot, **options)


# --- Favorite ---


@pytest.mark.parametrize(
    ("policy", "in_photos", "desired", "expected"),
    [
        ("fill_empty_only", None, False, None),
        ("fill_empty_only", None, True, True),
        ("fill_empty_only", False, False, None),
        ("fill_empty_only", False, True, True),
        ("fill_empty_only", True, False, None),
        ("fill_empty_only", True, True, None),
        ("immich_wins", None, False, False),
        ("immich_wins", None, True, True),
        ("immich_wins", False, False, None),
        ("immich_wins", False, True, True),
        ("immich_wins", True, False, False),
        ("immich_wins", True, True, None),
    ],
)
def test_favorite_write_per_policy(
    tmp_path: Path, policy: str, in_photos: bool | None, desired: bool, expected: bool | None
) -> None:
    """`in_photos` is None for a photo that is missing from the snapshot."""
    snapshot = {} if in_photos is None else _snapshot(favorite=in_photos)
    ops = _plan(_ledger(tmp_path), snapshot, {"favorite": desired}, conflict_policy=policy)
    assert [op.favorite for op in ops] == ([] if expected is None else [expected])


def test_unsnapshotted_photo_keeps_its_other_writes_without_the_favorite(tmp_path: Path) -> None:
    (op,) = _plan(_ledger(tmp_path), {}, {"albums": [TRIPS], "favorite": False})
    assert (op.albums_to_add, op.favorite) == ((TRIPS,), None)


# --- Delta records ---


def test_delta_record_read_from_a_queue_file(tmp_path: Path) -> None:
    queue = tmp_path.resolve() / "queue.jsonl"
    record = {
        "uuid": U1,
        "immich_asset_id": "asset-1",
        "add_albums": [PETS, "Family"],
        "add_keywords": ["immich:dog", "private"],
        "remove_albums": [TRIPS],
    }
    queue.write_text(json.dumps(record) + "\n", encoding="utf-8")

    (op,) = reconcile_operations(
        read_jsonl_queue(queue),
        ledger=_ledger(tmp_path, TRIPS, KEEP),
        snapshot=_snapshot(TRIPS, KEEP),
    )

    # Unmanaged names are ignored, and the album the record does not name stays.
    assert op.albums_to_add == (PETS,)
    assert op.keywords_to_add == ("immich:dog",)
    assert op.albums_to_remove == (TRIPS,)
    assert dict(op.album_ids_to_remove) == {TRIPS: f"ID-{TRIPS}"}
    assert op.source_assets == ("asset-1",)


def test_asset_id_is_preferred_over_immich_asset_id(tmp_path: Path) -> None:
    (op,) = _plan(
        _ledger(tmp_path),
        {},
        {"asset_id": "full", "immich_asset_id": "delta", "add_albums": [PETS]},
    )
    assert op.source_assets == ("full",)


def test_delta_records_of_one_photo_are_merged(tmp_path: Path) -> None:
    (op,) = _plan(
        _ledger(tmp_path, TRIPS, KEEP),
        _snapshot(TRIPS, KEEP),
        {"immich_asset_id": "b", "add_albums": [PETS], "add_keywords": ["immich:b"]},
        {"immich_asset_id": "a", "add_albums": ["Immich/Zoo"], "add_keywords": ["immich:a"]},
        {"immich_asset_id": "a", "remove_albums": [TRIPS]},
    )
    assert op.albums_to_add == (PETS, "Immich/Zoo")
    assert op.keywords_to_add == ("immich:a", "immich:b")
    assert op.albums_to_remove == (TRIPS,)
    assert op.source_assets == ("a", "b")


@pytest.mark.parametrize("existing", [None, _snapshot(TRIPS, PETS)])
@pytest.mark.parametrize("extra", [{}, {"albums": None, "keywords": None, "remove_albums": None}])
def test_keyword_only_delta_keeps_bridge_written_albums(
    tmp_path: Path, extra: dict[str, Any], existing: dict[str, PhotoSnapshotItem] | None
) -> None:
    (op,) = _plan(
        _ledger(tmp_path, TRIPS, PETS), existing or {}, {"add_keywords": ["immich:dog"], **extra}
    )
    assert op.keywords_to_add == ("immich:dog",)
    assert (op.albums_to_add, op.albums_to_remove) == ((), ())


def test_null_delta_lists_are_ignored(tmp_path: Path) -> None:
    nulls = {"add_albums": None, "add_keywords": None, "remove_albums": None}
    assert _plan(_ledger(tmp_path, TRIPS), _snapshot(TRIPS), nulls) == []


def test_full_state_record_still_removes_what_no_record_wants(tmp_path: Path) -> None:
    """One full-state record is enough, and a delta's `add_albums` counts as wanted."""
    ops = _plan(
        _ledger(tmp_path, TRIPS, PETS),
        _snapshot(TRIPS, PETS),
        {"add_albums": [PETS]},
        {"albums": []},
    )
    assert [(op.albums_to_add, op.albums_to_remove) for op in ops] == [((), (TRIPS,))]


def test_explicit_removal_skips_protected_and_foreign_albums(tmp_path: Path) -> None:
    """Only a managed, non-protected album that the bridge wrote is removed."""
    ops = _plan(
        _ledger(tmp_path, TRIPS, KEEP, protected_albums=(KEEP,)),
        _snapshot(TRIPS, KEEP, PETS, "Family"),
        {"remove_albums": [TRIPS, KEEP, PETS, "Family"]},
    )
    assert [op.albums_to_remove for op in ops] == [(TRIPS,)]


def test_delta_already_applied_plans_nothing(tmp_path: Path) -> None:
    ops = _plan(
        _ledger(tmp_path, TRIPS, PETS),
        _snapshot(PETS, keywords=("immich:dog",), favorite=True),
        {
            "add_albums": [PETS],
            "add_keywords": ["immich:dog"],
            "remove_albums": [TRIPS],
            "favorite": True,
        },
    )
    assert ops == []


# --- Order of the records in one batch ---

ADD = {"add_albums": [TRIPS]}
REMOVE = {"remove_albums": [TRIPS]}
FULL_STATE = {"albums": [TRIPS]}
BOTH = {"add_albums": [TRIPS], "remove_albums": [TRIPS]}


@pytest.mark.parametrize(
    ("deltas", "wanted"),
    [
        ((REMOVE, ADD), True),
        ((ADD, REMOVE), False),
        ((REMOVE, ADD, REMOVE), False),
        ((ADD, REMOVE, ADD), True),
        ((REMOVE, FULL_STATE), True),
        ((FULL_STATE, REMOVE), False),
        ((REMOVE, {"add_keywords": []}, ADD), True),
        ((BOTH,), False),
        ((BOTH, ADD), True),
    ],
)
@pytest.mark.parametrize("in_photos", [True, False])
def test_last_change_to_an_album_wins(
    tmp_path: Path, deltas: tuple[dict[str, Any], ...], wanted: bool, in_photos: bool
) -> None:
    ledger = _ledger(tmp_path, *([TRIPS] if in_photos else []))
    ops = _plan(ledger, _snapshot(*([TRIPS] if in_photos else [])), *deltas)
    expected = [] if wanted == in_photos else [((TRIPS,), ()) if wanted else ((), (TRIPS,))]
    assert [(op.albums_to_add, op.albums_to_remove) for op in ops] == expected


def test_later_change_leaves_the_other_albums_alone(tmp_path: Path) -> None:
    (op,) = _plan(
        _ledger(tmp_path, TRIPS, KEEP),
        _snapshot(TRIPS, KEEP),
        {"add_albums": [PETS, "Immich/Zoo"], "remove_albums": [TRIPS, KEEP]},
        {"add_albums": [KEEP], "remove_albums": [PETS]},
    )
    assert (op.albums_to_add, op.albums_to_remove) == (("Immich/Zoo",), (TRIPS,))


@pytest.mark.parametrize(("first", "second"), [("NFC", "NFD"), ("NFD", "NFC")])
def test_later_change_matches_the_album_in_any_spelling(
    tmp_path: Path, first: Literal["NFC", "NFD"], second: Literal["NFC", "NFD"]
) -> None:
    earlier, later = (unicodedata.normalize(form, "Immich/Caf\u00e9") for form in (first, second))
    removed_then_added = [{"remove_albums": [earlier]}, {"add_albums": [later]}]
    assert _plan(_ledger(tmp_path, earlier), _snapshot(earlier), *removed_then_added) == []
    added_then_removed = [{"add_albums": [earlier]}, {"remove_albums": [later]}]
    assert _plan(_ledger(tmp_path), _snapshot(), *added_then_removed) == []


# --- Malformed list fields ---

LIST_FIELDS = ("albums", "add_albums", "remove_albums", "keywords", "add_keywords")
NOT_NAME_LISTS = (TRIPS, "", True, False, 0, 1, 1.5, {TRIPS: 1}, [PETS, 1], [None], [[TRIPS]])


@pytest.mark.parametrize("value", NOT_NAME_LISTS, ids=repr)
@pytest.mark.parametrize("field", LIST_FIELDS)
def test_record_with_a_malformed_list_is_rejected_alone(
    tmp_path: Path, field: str, value: object
) -> None:
    """Nothing of the record is used, and the records of other photos are still planned."""
    malformed = {"uuid": U1, "favorite": True, "albums": [PETS], field: value}
    ops = reconcile_operations(
        [malformed, {"uuid": U2, "add_albums": [PETS]}],
        ledger=_ledger(tmp_path, TRIPS),
        snapshot=_snapshot(TRIPS),
    )
    assert [(op.uuid, op.albums_to_add, op.albums_to_remove) for op in ops] == [(U2, (PETS,), ())]
    assert not has_valid_name_lists(malformed)


@pytest.mark.parametrize("malformed_first", [True, False])
@pytest.mark.parametrize(
    "valid", [{"albums": [PETS]}, {"albums": [PETS], "remove_albums": [TRIPS]}]
)
def test_malformed_record_holds_back_removals_of_its_photo(
    tmp_path: Path, valid: dict[str, Any], malformed_first: bool
) -> None:
    """The rejected record may be the one that names the album, so the album must stay."""
    records = [{"albums": TRIPS}, valid]
    (op,) = _plan(
        _ledger(tmp_path, TRIPS),
        _snapshot(TRIPS),
        *(records if malformed_first else reversed(records)),
    )
    assert (op.albums_to_add, op.albums_to_remove) == ((PETS,), ())


@pytest.mark.parametrize("value", [None, [], [TRIPS]])
def test_missing_null_and_string_lists_are_valid(value: object) -> None:
    assert has_valid_name_lists({"uuid": U1})
    assert has_valid_name_lists(dict.fromkeys(LIST_FIELDS, value))
