"""Stack planner: which Immich assets of one Apple photo are grouped, and which is the cover."""

from __future__ import annotations

import random
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from cloudalbumsync.cli import _bridge_record
from cloudalbumsync.immich import ExportDbPathIndex
from cloudalbumsync.models import ImmichConfig
from cloudalbumsync.stacks import StackGroup, StackKind, StackPlan, plan_stacks
from tests.test_burst_frames import _cfg

U1 = "11111111-1111-4111-8111-11111111111A"
U2 = "22222222-2222-4222-8222-22222222222B"
U3 = "33333333-3333-4333-8333-33333333333C"

ORIGINAL = "IMG_0001_11111111.HEIC"
EDITED = "IMG_0001_11111111_edited.jpeg"
JPEG = "IMG_0001_11111111.jpeg"
RAW = "IMG_0001_11111111.dng"
VIDEO = "IMG_0001_11111111.mov"


def _rec(name: str, uid: str = U1, **fields: Any) -> dict[str, Any]:
    """Return an eligible record whose asset ID is its file name."""
    return {
        "uuid": uid,
        "asset_id": name,
        "originalPath": f"/ext/2026/{name}",
        "updatedAt": "2026-12-23T00:00:00.000Z",
        "favorite": False,
        "isEdited": False,
        "visibility": "timeline",
        "ownerId": "owner-1",
    } | fields


def _plan(*records: dict[str, Any]) -> StackPlan:
    """Plan with every asset unstacked."""
    return plan_stacks(records, {str(rec.get("asset_id")) for rec in records})


@pytest.mark.parametrize(
    ("names", "kind"),
    [
        ((EDITED, ORIGINAL), "edited_original"),
        ((EDITED, RAW), "edited_original"),
        ((JPEG, RAW), "raw_jpeg"),
        ((EDITED, JPEG, RAW), "edited_raw_jpeg"),
        ((ORIGINAL, JPEG), "other"),
    ],
    ids=["edited+original", "edited-raw-without-jpeg", "raw+jpeg", "all-three", "two-originals"],
)
def test_group_kind_and_cover_first_order(names: tuple[str, ...], kind: StackKind) -> None:
    plan = _plan(*(_rec(name) for name in reversed(names)))
    assert plan == StackPlan(
        groups=(StackGroup(uuid=U1, asset_ids=names, kind=kind),),
        multi_asset_photos=1,
        removable_items=len(names) - 1,
    )


def test_original_with_edited_in_its_own_name_is_not_the_cover() -> None:
    original = "my_edited_photo_11111111.HEIC"
    edited = "my_edited_photo_11111111_edited.jpeg"
    # Asset IDs and paths both favor the original, so only the file stem can decide.
    plan = _plan(
        _rec(original, asset_id="a", originalPath=f"/ext/2025/{original}"),
        _rec(edited, asset_id="b"),
    )
    assert plan.groups == (StackGroup(uuid=U1, asset_ids=("b", "a"), kind="edited_original"),)


def test_edited_in_a_folder_name_does_not_make_an_original_edited() -> None:
    folder = "/ext/trip_edited"
    plan = _plan(
        _rec(JPEG, originalPath=f"{folder}/{JPEG}"), _rec(RAW, originalPath=f"{folder}/{RAW}")
    )
    assert [(g.asset_ids, g.kind) for g in plan.groups] == [((JPEG, RAW), "raw_jpeg")]


def test_asset_flagged_as_edited_counts_as_edited_still() -> None:
    plan = _plan(_rec(ORIGINAL), _rec(JPEG, isEdited=True))
    assert [(g.asset_ids, g.kind) for g in plan.groups] == [((JPEG, ORIGINAL), "edited_original")]


def test_cover_ties_use_path_then_asset_id() -> None:
    plan = _plan(
        _rec("x", asset_id="a", originalPath="/ext/2.heic"),
        _rec("x", asset_id="c", originalPath="/ext/1.heic"),
        _rec("x", asset_id="b", originalPath="/ext/1.heic"),
    )
    assert plan.groups[0].asset_ids == ("b", "c", "a")


def test_live_photo_is_counted_but_not_grouped_or_skipped() -> None:
    assert _plan(_rec(ORIGINAL), _rec(VIDEO, visibility="hidden")) == StackPlan(
        multi_asset_photos=1
    )
    # The video stays out even when Immich shows it on the timeline.
    assert _plan(_rec(ORIGINAL), _rec(VIDEO)) == StackPlan(multi_asset_photos=1)


def test_ineligible_assets_do_not_affect_the_rest_of_the_photo() -> None:
    hidden_video = _rec(VIDEO, visibility="hidden", ownerId="owner-2", favorite=True)
    records = [_rec(ORIGINAL), _rec(EDITED), hidden_video]
    plan = plan_stacks(records, {ORIGINAL, EDITED})
    assert [g.asset_ids for g in plan.groups] == [(EDITED, ORIGINAL)]
    assert plan.removable_items == 1


@pytest.mark.parametrize("visibility", ["hidden", "archive", "locked", "new-value", "", None])
def test_only_timeline_assets_are_eligible(visibility: str | None) -> None:
    plan = _plan(_rec(ORIGINAL), _rec(EDITED, visibility=visibility))
    assert plan == StackPlan(multi_asset_photos=1)


def test_missing_visibility_is_not_eligible() -> None:
    edited = _rec(EDITED)
    del edited["visibility"]
    assert _plan(_rec(ORIGINAL), edited) == StackPlan(multi_asset_photos=1)


def test_burst_frames_are_never_grouped() -> None:
    assert _plan(_rec("a.heic", U1), _rec("b.heic", U2), _rec("c.heic", U3)) == StackPlan()


@pytest.mark.parametrize(
    ("changes", "unstacked", "counts"),
    [
        ({"ownerId": "owner-2", "favorite": True}, {EDITED}, (1, 0, 0)),
        ({"ownerId": "owner-2", "favorite": True}, {EDITED, ORIGINAL}, (0, 1, 0)),
        ({"favorite": True}, {EDITED, ORIGINAL}, (0, 0, 1)),
        ({"favorite": None}, {EDITED, ORIGINAL}, (0, 0, 1)),
    ],
    ids=["already-stacked-first", "owner-before-favorite", "favorite", "unknown-favorite"],
)
def test_skipped_photo_has_exactly_one_reason(
    changes: dict[str, Any], unstacked: set[str], counts: tuple[int, int, int]
) -> None:
    plan = plan_stacks([_rec(EDITED), _rec(ORIGINAL, **changes)], unstacked)
    assert plan.groups == ()
    assert (plan.already_stacked, plan.mixed_owner, plan.mixed_favorite) == counts
    assert (plan.multi_asset_photos, plan.removable_items) == (1, 0)


def test_photo_with_one_eligible_asset_is_not_counted_as_skipped() -> None:
    assert plan_stacks([_rec(ORIGINAL), _rec(VIDEO)], set()) == StackPlan(multi_asset_photos=1)


@pytest.mark.parametrize(
    "bad",
    [
        {"uuid": "not-a-uuid"},
        {"uuid": ""},
        {"uuid": None},
        {"asset_id": ""},
        {"asset_id": " "},
        {"asset_id": None},
    ],
)
def test_records_without_valid_uuid_or_asset_id_are_ignored(bad: dict[str, Any]) -> None:
    assert _plan(_rec(ORIGINAL), _rec(EDITED, **bad)) == StackPlan()


def test_uuid_spelling_does_not_split_a_photo() -> None:
    plan = _plan(_rec(ORIGINAL, U1.lower()), _rec(EDITED, f" {U1} "))
    assert [g.uuid for g in plan.groups] == [U1]


def test_repeated_asset_counts_once_and_its_newest_record_wins() -> None:
    assert _plan(_rec(ORIGINAL), _rec(ORIGINAL)) == StackPlan()
    newer = _rec(ORIGINAL, updatedAt="2026-12-24T00:00:00.000Z", visibility="archive")
    for records in ([_rec(ORIGINAL), newer, _rec(EDITED)], [newer, _rec(EDITED), _rec(ORIGINAL)]):
        assert _plan(*records) == StackPlan(multi_asset_photos=1)


def test_asset_listed_under_two_photos_is_in_one_group_only() -> None:
    records = [_rec("shared.heic", U1), _rec("a.heic", U1), _rec("shared.heic", U2)]
    records += [_rec("b.heic", U2), _rec("c.heic", U2)]
    for ordered in (records, records[::-1]):
        ids = [asset_id for group in _plan(*ordered).groups for asset_id in group.asset_ids]
        assert len(ids) == len(set(ids))
    assert _plan(*records) == _plan(*records[::-1])


def test_empty_input_gives_an_empty_plan() -> None:
    assert plan_stacks([], set()) == StackPlan()


@pytest.mark.parametrize("seed", [1, 7, 42, 145])
def test_plan_does_not_depend_on_record_order(seed: int) -> None:
    records = [
        *(_rec(name) for name in (EDITED, JPEG, RAW, VIDEO)),
        *(_rec(f"u2-{n}.heic", U2, originalPath="/ext/same.heic") for n in range(4)),
        _rec("u3-a.heic", U3),
        _rec("u3-b.heic", U3, favorite=True),
    ]
    expected = StackPlan(
        groups=(
            StackGroup(uuid=U1, asset_ids=(EDITED, JPEG, RAW), kind="edited_raw_jpeg"),
            StackGroup(uuid=U2, asset_ids=tuple(f"u2-{n}.heic" for n in range(4)), kind="other"),
        ),
        multi_asset_photos=3,
        removable_items=5,
        mixed_favorite=1,
    )
    random.Random(seed).shuffle(records)
    assert _plan(*records) == expected


def test_bridge_record_carries_visibility_and_owner(tmp_path: Path) -> None:
    config = replace(_cfg(tmp_path), immich=ImmichConfig(external_root="/ext"))
    index = ExportDbPathIndex({f"2026/{ORIGINAL}": U1})
    asset = {"id": "as1", "originalPath": f"/ext/2026/{ORIGINAL}"}
    full = _bridge_record(asset | {"visibility": "archive", "ownerId": "o1"}, index, config, {})
    assert full is not None
    assert (full["visibility"], full["ownerId"]) == ("archive", "o1")
    bare = _bridge_record(asset, index, config, {})
    assert bare is not None
    assert (bare["visibility"], bare["ownerId"]) == (None, None)
