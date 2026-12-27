"""Pure count of the people named in Apple Photos and in Immich.

No network, file or Photos access, and the result holds numbers only, never a name.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass


@dataclass(frozen=True)
class PeopleCounts:
    """How many names of the archived photos exist in Immich, and who is in Immich."""

    archived_photos_with_names: int
    distinct_names: int
    names_in_immich: int
    names_missing_in_immich: int
    immich_named_people: int
    immich_unnamed_people: int
    # Names, not people: a name that three Immich people share counts once.
    duplicate_names_in_immich: int


def count_people(
    persons: Mapping[str, tuple[str, ...] | None], archived: Set[str], immich_names: Iterable[str]
) -> PeopleCounts:
    """Compare the names on archived photos with the people in Immich.

    `persons` maps photo UUIDs to names, or to None if they were not recorded; `archived` holds
    the UUIDs in `export.db`, in the same spelling. `immich_names` has one entry per Immich
    person, empty for an unnamed one.
    """
    photo_names = [_keys(names or ()) for uuid, names in persons.items() if uuid in archived]
    wanted = frozenset[str]().union(*photo_names)
    people = list(immich_names)
    known = Counter(_key(name) for name in people if name)
    found = len(wanted & known.keys())
    return PeopleCounts(
        archived_photos_with_names=sum(bool(names) for names in photo_names),
        distinct_names=len(wanted),
        names_in_immich=found,
        names_missing_in_immich=len(wanted) - found,
        immich_named_people=known.total(),
        immich_unnamed_people=len(people) - known.total(),
        duplicate_names_in_immich=sum(count > 1 for count in known.values()),
    )


def _keys(names: Iterable[str]) -> frozenset[str]:
    return frozenset(_key(name) for name in names if name)


def _key(name: str) -> str:
    """Return the name as Immich compares it when it imports faces: `name.toLowerCase()`.

    No `casefold`, trimming or Unicode normalization: Immich would create a second person for a
    name that differs in one of these ways, so it must not count as found.
    """
    return name.lower()
