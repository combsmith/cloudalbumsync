"""Pure planner that groups the Immich assets of one Apple photo into stacks."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Literal

from .reconciler import media_priority
from .sync_db import is_valid_uuid

StackKind = Literal["edited_original", "raw_jpeg", "edited_raw_jpeg", "other"]
_SkipReason = Literal["already_stacked", "mixed_owner", "mixed_favorite"]
_FileType = Literal["edited", "original", "raw"]

# Values of `media_priority`.
_RAW_PRIORITY = 2
_VIDEO_PRIORITY = 1

_KINDS: dict[frozenset[_FileType], StackKind] = {
    frozenset({"edited", "original"}): "edited_original",
    frozenset({"edited", "raw"}): "edited_original",
    frozenset({"original", "raw"}): "raw_jpeg",
    frozenset({"edited", "original", "raw"}): "edited_raw_jpeg",
}


@dataclass(frozen=True)
class StackGroup:
    """Assets of one Apple photo to stack; the first asset ID is the cover."""

    uuid: str
    asset_ids: tuple[str, ...]
    kind: StackKind


@dataclass(frozen=True)
class StackPlan:
    """Stacks to create, sorted by UUID, and counts of photos that were looked at or skipped."""

    groups: tuple[StackGroup, ...] = ()
    # Photos with more than one Immich asset, before any eligibility check.
    multi_asset_photos: int = 0
    # Extra timeline items that disappear when every group is stacked.
    removable_items: int = 0
    already_stacked: int = 0
    mixed_owner: int = 0
    mixed_favorite: int = 0


def plan_stacks(records: Iterable[dict[str, Any]], unstacked_ids: Collection[str]) -> StackPlan:
    """Plan one stack for each Apple photo that has at least two eligible assets.

    `records` are bridge records; `unstacked_ids` are the assets Immich reports as not stacked.
    The result does not depend on the order of `records`.
    """
    photos = _assets_by_uuid(records)
    groups: list[StackGroup] = []
    skipped: Counter[_SkipReason] = Counter()
    for uid in sorted(photos):
        eligible = [rec for rec in photos[uid] if _is_eligible(rec)]
        if len(eligible) < 2:
            continue
        reason = _skip_reason(eligible, unstacked_ids)
        if reason is None:
            groups.append(_build_group(uid, eligible))
        else:
            skipped[reason] += 1
    return StackPlan(
        groups=tuple(groups),
        multi_asset_photos=sum(len(assets) > 1 for assets in photos.values()),
        removable_items=sum(len(group.asset_ids) - 1 for group in groups),
        already_stacked=skipped["already_stacked"],
        mixed_owner=skipped["mixed_owner"],
        mixed_favorite=skipped["mixed_favorite"],
    )


def _assets_by_uuid(records: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Group valid records by Apple UUID, keeping only the newest record of each asset."""
    valid = [rec for rec in records if _photo_uuid(rec) and _has_asset_id(rec)]
    newest = {rec["asset_id"]: rec for rec in sorted(valid, key=_age_key)}
    photos: dict[str, list[dict[str, Any]]] = {}
    for rec in newest.values():
        photos.setdefault(_photo_uuid(rec), []).append(rec)
    return photos


def _photo_uuid(rec: dict[str, Any]) -> str:
    """Return the Apple UUID in the reconciler's spelling, or an empty string if invalid."""
    uid = str(rec.get("uuid", "")).strip().upper()
    return uid if is_valid_uuid(uid) else ""


def _has_asset_id(rec: dict[str, Any]) -> bool:
    asset_id = rec.get("asset_id")
    return isinstance(asset_id, str) and bool(asset_id.strip())


def _age_key(rec: dict[str, Any]) -> tuple[str, str]:
    """Order by `updatedAt`, then by content so that equal times do not depend on input order."""
    return str(rec.get("updatedAt", "")), json.dumps(rec, sort_keys=True, default=str)


def _is_eligible(rec: dict[str, Any]) -> bool:
    return rec.get("visibility") == "timeline" and media_priority(rec) != _VIDEO_PRIORITY


def _skip_reason(
    eligible: list[dict[str, Any]], unstacked_ids: Collection[str]
) -> _SkipReason | None:
    if any(rec["asset_id"] not in unstacked_ids for rec in eligible):
        return "already_stacked"
    if _differs(eligible, "ownerId"):
        return "mixed_owner"
    if _differs(eligible, "favorite"):
        return "mixed_favorite"
    return None


def _differs(records: list[dict[str, Any]], field: str) -> bool:
    return any(rec.get(field) != records[0].get(field) for rec in records)


def _build_group(uid: str, eligible: list[dict[str, Any]]) -> StackGroup:
    ordered = sorted(eligible, key=_cover_key)
    file_types = frozenset(_file_type(rec) for rec in ordered)
    return StackGroup(
        uuid=uid,
        asset_ids=tuple(rec["asset_id"] for rec in ordered),
        kind=_KINDS.get(file_types, "other"),
    )


def _cover_key(rec: dict[str, Any]) -> tuple[int, bool, str, str]:
    """Sort the best cover first."""
    path = str(rec.get("originalPath", ""))
    return -media_priority(rec), not _has_edited_stem(rec), path, rec["asset_id"]


def _has_edited_stem(rec: dict[str, Any]) -> bool:
    """Return True for the name osxphotos gives an edited copy, such as `IMG_0001_edited.jpeg`."""
    return PurePosixPath(str(rec.get("originalPath", ""))).stem.lower().endswith("_edited")


def _file_type(rec: dict[str, Any]) -> _FileType:
    """Classify a still by its own file name.

    `media_priority` also sees `_edited` inside an original's name or folder, which would label
    a photo with an edited copy as two edited stills.
    """
    if media_priority(rec) == _RAW_PRIORITY:
        return "raw"
    return "edited" if _has_edited_stem(rec) or rec.get("isEdited") else "original"
