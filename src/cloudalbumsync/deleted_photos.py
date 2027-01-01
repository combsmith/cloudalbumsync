"""Pure count of the photos deleted in Apple Photos that Immich still shows.

No network, file or Photos access: `health.py` collects the data for `cas doctor --probe-immich`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from .hidden_photos import EXPOSED, tally_visibility
from .hidden_photos import HINTS as HIDDEN_HINTS

NO_MANIFEST = "no_manifest"
# States that mean the same for both checks and need the same action.
_SHARED_STATES = (
    "no_match",
    "no_snapshot",
    "snapshot_unreadable",
    "no_export_db",
    "export_db_unreadable",
    "no_key",
)
# One fixed hint per state, below the 240-character limit of `mcp_safe_text`. The states of a
# failed Immich request have their hints in `health.py`.
HINTS: Mapping[str, str] = MappingProxyType(
    {
        **{state: HIDDEN_HINTS[state] for state in _SHARED_STATES},
        "ok": (
            "No deleted photo was found in the Immich timeline. Archived ones can still be opened "
            "in Immich. Photos deleted since the last `cas sync` are not counted."
        ),
        EXPOSED: (
            "Photos that you deleted in Apple Photos are still in the Immich timeline. "
            "`cas` keeps deleted photos on the NAS on purpose, so Immich keeps showing them. This "
            "check changed nothing."
        ),
        "unknown_visibility": (
            "Immich did not say whether some deleted photos are in the timeline. Check whether a "
            "newer version of Immich or cloudalbumsync is available."
        ),
        "export_db_incomplete": (
            "export.db does not list some deleted photos, so they could not be looked up in "
            "Immich. None of those found in Immich is in the timeline."
        ),
        "not_in_immich": (
            "Immich returned no asset for some deleted photos: not scanned yet, deleted in Immich, "
            "or in its locked folder. None of those found is in the timeline. Try again after the "
            "next library scan."
        ),
        NO_MANIFEST: (
            "There is no cas-manifest.json in state_dir, so deleted photos are not known. Run "
            "`cas sync` (with the same --profile or --config) to create it."
        ),
        "manifest_unreadable": (
            "cas-manifest.json in state_dir is damaged or cannot be read. Run `cas sync` (with "
            "the same --profile or --config) to write it again."
        ),
        "manifest_unsupported": (
            "cas-manifest.json in state_dir is from a newer version. Update cloudalbumsync."
        ),
        "other_library": (
            "cas-manifest.json in state_dir belongs to another Photos library. Check "
            "photos.library_path and state_dir."
        ),
        "library_unknown": (
            "The Photos library could not be identified, so cas-manifest.json cannot be matched "
            "to it; `photos_sqlite` in this report shows the reason."
        ),
        "snapshot_empty": (
            "The saved Photos snapshot holds no photos, which does not prove that all were "
            "deleted. Run `cas export` (with the same --profile or --config) to save a new one."
        ),
    }
)


@dataclass(frozen=True)
class DeletedExposure:
    """Counts of deleted photos, never of files; the Immich counts are None if nothing matched."""

    state: str
    deleted: int
    exported: int
    timeline: int | None = None
    archived: int | None = None

    def to_check(self, snapshot_age_seconds: int) -> dict[str, Any]:
        """Return the doctor entry with counts."""
        check: dict[str, Any] = {
            "state": self.state,
            "hint": HINTS[self.state],
            "deleted_photos": self.deleted,
            "in_export_db": self.exported,
            "snapshot_age_seconds": snapshot_age_seconds,
        }
        if self.timeline is not None:
            check |= {"in_timeline": self.timeline, "archived": self.archived}
        return check


def evaluate_deleted(
    gone: Set[str], exported: Set[str], records: Iterable[Mapping[str, Any]]
) -> DeletedExposure:
    """Count the archived photos that are gone from Apple Photos and that Immich shows.

    `records` holds the `uuid` and `visibility` of every Immich asset that matches `export.db`,
    and `exported` the photos in `export.db`. A gone photo that is not in `export.db`, or that has
    no record, was not found in Immich, so it never leads to `ok`. All UUIDs are upper case.
    """
    tally = tally_visibility(gone, records)
    deleted_count, exported_count = len(gone), len(gone & exported)
    if not tally.matched:
        return DeletedExposure("no_match", deleted_count, exported_count)
    state = "ok"
    if tally.timeline:
        state = EXPOSED
    elif tally.unknown:
        state = "unknown_visibility"
    elif exported_count < deleted_count:
        state = "export_db_incomplete"
    elif gone - tally.found:
        state = "not_in_immich"
    return DeletedExposure(
        state, deleted_count, exported_count, len(tally.timeline), len(tally.archived)
    )
