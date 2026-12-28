"""Pure count of the photos hidden in Apple Photos that Immich still shows.

No network, file or Photos access: `health.py` collects the data for `cas doctor --probe-immich`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

EXPOSED = "exposed"
_NEW_SNAPSHOT = (
    "Run `cas export` (with the same --profile or --config) to save a new one, then try again."
)
# One fixed hint per state, below the 240-character limit of `mcp_safe_text`. The states of a
# failed Immich request have their hints in `health.py`.
HINTS: Mapping[str, str] = MappingProxyType(
    {
        "ok": (
            "No hidden photo was found in the Immich timeline. Archived ones can still be opened "
            "in Immich. Photos hidden after the snapshot was saved are not counted."
        ),
        EXPOSED: (
            "Photos that you hid in Apple Photos appear in the Immich timeline, where anyone who "
            "uses this Immich account can see them. This check changed nothing; you can move them "
            "to the locked folder in Immich."
        ),
        "no_match": (
            "No Immich asset matches export.db, so nothing could be checked. Check "
            "immich.external_root and that Immich has scanned the external library."
        ),
        "unknown_visibility": (
            "Immich did not say whether some hidden photos are in the timeline. Check whether a "
            "newer version of Immich or cloudalbumsync is available."
        ),
        "no_snapshot": f"There is no saved Photos snapshot. {_NEW_SNAPSHOT}",
        "snapshot_outdated": (
            f"The saved Photos snapshot does not say which photos are hidden. {_NEW_SNAPSHOT}"
        ),
        "snapshot_unreadable": f"The saved Photos snapshot cannot be read. {_NEW_SNAPSHOT}",
        "no_export_db": (
            "There is no export.db in state_dir, so no photo can be matched. Run `cas sync` first."
        ),
        "export_db_unreadable": (
            "export.db in state_dir cannot be read. If an export is running, try again after it."
        ),
        "no_key": "No usable Immich API key; `immich_account` in this report shows the reason.",
    }
)


@dataclass(frozen=True)
class HiddenExposure:
    """Counts of hidden photos, never of files; the Immich counts are None if nothing matched."""

    state: str
    hidden: int
    exported: int
    timeline: int | None = None
    archived: int | None = None

    def to_check(self, snapshot_age_seconds: int) -> dict[str, Any]:
        """Return the doctor entry with counts."""
        check: dict[str, Any] = {
            "state": self.state,
            "hint": HINTS[self.state],
            "hidden_photos": self.hidden,
            "exported": self.exported,
            "snapshot_age_seconds": snapshot_age_seconds,
        }
        if self.timeline is not None:
            check |= {"in_timeline": self.timeline, "archived": self.archived}
        return check


@dataclass(frozen=True)
class VisibilityTally:
    """Photos by what Immich says about their files; a photo in `timeline` is not in `archived`."""

    matched: bool  # whether there was any record at all
    timeline: frozenset[str]
    archived: frozenset[str]
    unknown: frozenset[str]
    found: frozenset[str]  # with a record of any visibility


def tally_visibility(uuids: Set[str], records: Iterable[Mapping[str, Any]]) -> VisibilityTally:
    """Sort the photos in `uuids` by the visibility of their Immich assets.

    A photo with several files counts once, as in the timeline if any of its files is.
    """
    matched = False
    timeline: set[str] = set()
    archived: set[str] = set()
    unknown: set[str] = set()
    found: set[str] = set()
    for record in records:
        matched = True
        uuid, visibility = record["uuid"], record["visibility"]
        if uuid not in uuids:
            continue
        found.add(uuid)
        if visibility == "timeline":
            timeline.add(uuid)
        elif visibility == "archive":
            archived.add(uuid)
        # Immich's `hidden` is the video half of a Live Photo, not a hidden photo.
        elif visibility not in ("hidden", "locked"):
            unknown.add(uuid)
    return VisibilityTally(
        matched,
        frozenset(timeline),
        frozenset(archived - timeline),
        frozenset(unknown),
        frozenset(found),
    )


def evaluate_exposure(
    hidden: Set[str], exported: Set[str], records: Iterable[Mapping[str, Any]]
) -> HiddenExposure:
    """Count the hidden photos that Immich shows.

    `records` holds the `uuid` and `visibility` of every Immich asset that matches `export.db`,
    hidden in Photos or not. All UUIDs are upper case.
    """
    tally = tally_visibility(hidden, records)
    hidden_count, exported_count = len(hidden), len(hidden & exported)
    if not tally.matched:
        return HiddenExposure("no_match", hidden_count, exported_count)
    state = "ok"
    if tally.timeline:
        state = EXPOSED
    elif tally.unknown:
        state = "unknown_visibility"
    return HiddenExposure(
        state, hidden_count, exported_count, len(tally.timeline), len(tally.archived)
    )
