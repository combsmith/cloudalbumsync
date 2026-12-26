"""Plan the forward album mirror (Photos to Immich, ADR-0007) without writing to Immich.

`select_albums`, `build_asset_map`, `match_albums` and `plan_album` are pure. `plan_mirror` adds
the Immich reads, which are only the server version, asset search, album list and album members.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ._safe_io import PinnedDir
from .album_paths import FOLDER_SEPARATOR, normalize_album_name
from .exceptions import MetadataBridgeError
from .immich import (
    MATCH_RATE_FLOOR,
    NO_LIVE_ASSETS,
    PATH_MISMATCH,
    ExportDbPathIndex,
    ImmichClient,
    fetch_album_assets,
    strip_external_root,
)
from .ledger import ProvenanceLedger, RecordedAlbums
from .models import AppConfig, MirrorAlbum, MirrorPhoto, MirrorSnapshot
from .photos_jxa import load_mirror_snapshot, snapshot_watermark
from .remediation import canary_hints

FORWARD_MIRROR_FILE = "forward_mirror.json"
STATE_PLANNED = "planned"
STATE_BLOCKED = "blocked"

BRIDGE_MANAGED = "bridge_managed"
PROTECTED = "protected"
SHARED = "shared"
NO_TITLE = "no_title"
UNMAPPABLE_NAME = "unmappable_name"
DUPLICATE_NAME = "duplicate_name"
AMBIGUOUS_IN_IMMICH = "ambiguous_in_immich"
SKIP_REASONS = (
    BRIDGE_MANAGED,
    PROTECTED,
    SHARED,
    NO_TITLE,
    UNMAPPABLE_NAME,
    DUPLICATE_NAME,
    AMBIGUOUS_IN_IMMICH,
)


@dataclass(frozen=True)
class MirrorInputs:
    """Everything the plan needs from this Mac, read before the first request."""

    prefix: str
    snapshot: MirrorSnapshot
    snapshot_age_seconds: int
    ledger: ProvenanceLedger
    recorded: RecordedAlbums
    index: ExportDbPathIndex
    external_root: str
    page_size: int


@dataclass(frozen=True)
class AlbumSelection:
    """Photos albums to mirror by their Immich name, and the count of skipped ones by reason."""

    albums: Mapping[str, tuple[MirrorPhoto, ...]]
    skipped: Mapping[str, int]


@dataclass(frozen=True)
class AssetMap:
    """Visible Immich asset ids by Apple UUID, with the counts behind the match rate."""

    asset_ids: Mapping[str, frozenset[str]]
    live_count: int
    matched_count: int
    owner_ids: frozenset[str]

    @property
    def match_rate(self) -> float | None:
        return self.matched_count / self.live_count if self.live_count else None

    @property
    def blocked_reason(self) -> str | None:
        rate = self.match_rate
        if rate is None:
            return NO_LIVE_ASSETS
        return PATH_MISMATCH if rate < MATCH_RATE_FLOOR else None


@dataclass(frozen=True)
class AlbumMatches:
    """Existing Immich albums by mirrored name, and the names that match no single album."""

    existing: Mapping[str, dict[str, Any]]
    ambiguous: frozenset[str]


@dataclass(frozen=True)
class PhotoCounts:
    """Photos of a mirrored album; each photo is counted exactly once."""

    already_there: int = 0
    to_add: int = 0
    hidden: int = 0
    not_exported: int = 0
    not_in_immich: int = 0


@dataclass(frozen=True)
class AlbumPlan:
    """What the mirror would do with one album."""

    name: str
    exists: bool
    photos: PhotoCounts
    # False when Immich returned fewer members than it counts, so `to_add` may be too high.
    membership_verified: bool = True


@dataclass(frozen=True)
class MirrorPlan:
    """The planned albums; not available for a blocked result."""

    albums: tuple[AlbumPlan, ...]
    skipped: Mapping[str, int]

    def summary(self) -> dict[str, Any]:
        """Return the counts only, without any album name."""
        totals: Counter[str] = Counter()
        for album in self.albums:
            totals.update(asdict(album.photos))
        return {
            "albums_planned": len(self.albums),
            "albums_existing": sum(album.exists for album in self.albums),
            "albums_unverified": sum(not album.membership_verified for album in self.albums),
            # A photo in two albums counts twice.
            "album_photos": {key: totals[key] for key in asdict(PhotoCounts())},
            "skipped_albums": {reason: self.skipped.get(reason, 0) for reason in SKIP_REASONS},
        }


@dataclass(frozen=True)
class MirrorResult:
    """Outcome of a dry run; `plan` is None when the mirror is blocked."""

    prefix: str
    checked_at: float
    snapshot_age_seconds: int
    photos_without_album_details: int
    live_assets: int
    matched_assets: int
    match_rate: float | None
    reason: str | None
    immich_requests: int
    immich_retries: int
    plan: MirrorPlan | None = None

    def summary(self) -> dict[str, Any]:
        """Return state, counts and times only: no album name, path or id."""
        payload: dict[str, Any] = {
            "state": STATE_PLANNED if self.plan is not None else STATE_BLOCKED,
            "reason": self.reason,
            "checked_at": self.checked_at,
            "snapshot_age_seconds": self.snapshot_age_seconds,
            "photos_without_album_details": self.photos_without_album_details,
            "live_assets": self.live_assets,
            "matched_assets": self.matched_assets,
            "match_rate": self.match_rate,
            "immich_requests": self.immich_requests,
            "immich_retries": self.immich_retries,
        }
        if self.reason is not None:
            payload["hint"] = canary_hints([self.reason])[0]["hint"]
        return payload | (self.plan.summary() if self.plan is not None else {})

    def to_dict(self) -> dict[str, Any]:
        """Return the full result for the user's own terminal, including album names."""
        payload = self.summary() | {"album_prefix": self.prefix}
        if self.plan is not None:
            payload["albums"] = [asdict(album) for album in self.plan.albums]
        return payload


def load_mirror_inputs(config: AppConfig, prefix: str, *, now_ts: float) -> MirrorInputs:
    """Read the saved snapshot, the bridge ledger and `export.db` without changing any file."""
    # Read the generation before the content: a replacement in between can only overstate the age.
    watermark = snapshot_watermark(config.state_dir)
    snapshot = _load_snapshot(config)
    ledger = ProvenanceLedger(
        config.state_dir,
        managed_album_prefixes=config.photos.managed_album_prefixes,
        protected_albums=config.photos.protected_albums,
        create=False,
    )
    try:
        recorded = ledger.recorded_albums()
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise MetadataBridgeError(
            "Cannot read the bridge ledger in state_dir, so albums made by the bridge cannot be "
            f"told apart ({type(exc).__name__})."
        ) from exc
    export_db = config.state_dir / "export.db"
    return MirrorInputs(
        prefix=prefix,
        snapshot=snapshot,
        snapshot_age_seconds=max(0, int(now_ts - watermark)),
        ledger=ledger,
        recorded=recorded,
        # Without export.db nothing matches, which blocks the plan.
        index=ExportDbPathIndex.from_export_db_copy(export_db, config.spool.dir)
        if export_db.exists()
        else ExportDbPathIndex({}),
        external_root=config.immich.external_root,
        page_size=config.immich.page_size,
    )


def _load_snapshot(config: AppConfig) -> MirrorSnapshot:
    command = "cas export" if config.profile is None else f"cas --profile {config.profile} export"
    advice = f"Run `{command}` to save a new one, then try again."
    try:
        snapshot = load_mirror_snapshot(config.state_dir)
    except FileNotFoundError as exc:
        raise MetadataBridgeError(f"There is no saved Photos snapshot. {advice}") from exc
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise MetadataBridgeError(
            f"The saved Photos snapshot cannot be read ({type(exc).__name__}). {advice}"
        ) from exc
    if snapshot is None:
        raise MetadataBridgeError(f"The saved Photos snapshot has no album data. {advice}")
    return snapshot


def select_albums(
    snapshot: MirrorSnapshot, *, prefix: str, ledger: ProvenanceLedger, recorded: RecordedAlbums
) -> AlbumSelection:
    """Choose the Photos albums to mirror; every other album is counted under one reason."""
    skipped: Counter[str] = Counter()
    by_name: dict[str, list[str]] = {}
    protected = frozenset(normalize_album_name(name) for name in ledger.protected_albums)
    for album in snapshot.albums:
        reason = _skip_reason(album, ledger=ledger, recorded=recorded, protected=protected)
        if reason is not None:
            skipped[reason] += 1
            continue
        name = normalize_album_name(prefix + _full_path(album))
        by_name.setdefault(name, []).append(album.album_id)
    skipped[DUPLICATE_NAME] = sum(len(ids) for ids in by_name.values() if len(ids) > 1)
    members: dict[str, list[MirrorPhoto]] = {}
    for photo in snapshot.photos:
        for album_id in photo.album_ids or ():
            members.setdefault(album_id, []).append(photo)
    return AlbumSelection(
        albums={
            name: tuple(members.get(ids[0], ()))
            for name, ids in sorted(by_name.items())
            if len(ids) == 1
        },
        skipped=skipped,
    )


def _full_path(album: MirrorAlbum) -> str:
    return FOLDER_SEPARATOR.join((*album.folders, album.title))


def _skip_reason(
    album: MirrorAlbum,
    *,
    ledger: ProvenanceLedger,
    recorded: RecordedAlbums,
    protected: frozenset[str],
) -> str | None:
    # Managed comes first: a flat bridge album has `/` in its title, like `Immich/Trips`.
    if ledger.is_managed_folder_album(_full_path(album)) or recorded.contains(
        album.album_id, _full_path(album)
    ):
        return BRIDGE_MANAGED
    if not protected.isdisjoint(_guarded_names(album)):
        return PROTECTED
    if album.shared:
        return SHARED
    if not album.title.strip():
        return NO_TITLE
    if any(not part.strip() or FOLDER_SEPARATOR in part for part in (*album.folders, album.title)):
        return UNMAPPABLE_NAME
    return None


def _guarded_names(album: MirrorAlbum) -> set[str]:
    """Return the names `protected_albums` is compared with: full path, parents and title."""
    parents = (FOLDER_SEPARATOR.join(album.folders[: end + 1]) for end in range(len(album.folders)))
    return {normalize_album_name(name) for name in (_full_path(album), album.title, *parents)}


def build_asset_map(
    assets: Iterable[dict[str, Any]], index: ExportDbPathIndex, external_root: str
) -> AssetMap:
    """Map Apple UUIDs to visible Immich assets; the match rate covers all assets under the root."""
    asset_ids: dict[str, set[str]] = {}
    owner_ids: set[str] = set()
    live = matched = 0
    for asset in assets:
        path = str(asset.get("originalPath", ""))
        if strip_external_root(path, external_root) is None:
            continue
        live += 1
        uid = index.resolve(path, external_root)
        if uid is None:
            continue
        matched += 1
        owner_ids.add(str(asset.get("ownerId") or ""))
        asset_id = asset.get("id")
        # Immich hides the video half of a Live Photo; it follows the photo by itself.
        if isinstance(asset_id, str) and asset_id and asset.get("visibility") != "hidden":
            asset_ids.setdefault(uid, set()).add(asset_id)
    return AssetMap(
        asset_ids={uid: frozenset(ids) for uid, ids in asset_ids.items()},
        live_count=live,
        matched_count=matched,
        owner_ids=frozenset(owner_ids),
    )


def match_albums(
    names: Iterable[str],
    albums: Iterable[dict[str, Any]],
    *,
    only_owned: bool,
    owner_ids: frozenset[str],
) -> AlbumMatches:
    """Find the user's own Immich album for each name.

    With `only_owned` the server already left out albums of other users. Otherwise an album
    counts as the user's own when its owner also owns the scanned assets, and a name with an
    album whose owner is unclear is ambiguous.
    """
    wanted = frozenset(names)
    found: dict[str, list[dict[str, Any]]] = {}
    unclear: set[str] = set()
    for album in albums:
        name = normalize_album_name(str(album.get("albumName", "")))
        if name not in wanted:
            continue
        owned = True if only_owned else _is_owned(album, owner_ids)
        if owned is False:
            continue
        if owned is None or not isinstance(album.get("id"), str) or not album["id"]:
            unclear.add(name)
        found.setdefault(name, []).append(album)
    ambiguous = unclear | {name for name, rows in found.items() if len(rows) > 1}
    return AlbumMatches(
        existing={name: rows[0] for name, rows in found.items() if name not in ambiguous},
        ambiguous=frozenset(ambiguous),
    )


def _is_owned(album: dict[str, Any], owner_ids: frozenset[str]) -> bool | None:
    """Tell whether the user owns `album`, or None when the answer does not show it."""
    owner = _album_owner(album)
    if owner is None or len(owner_ids) != 1 or "" in owner_ids:
        return None
    return owner in owner_ids


def _album_owner(album: dict[str, Any]) -> str | None:
    owner_id = album.get("ownerId")  # Immich 2.x
    if isinstance(owner_id, str) and owner_id:
        return owner_id
    users = album.get("albumUsers")  # from 3.0 on, the first entry is the owner
    first = users[0] if isinstance(users, list) and users else None
    if not isinstance(first, dict) or first.get("role") != "owner":
        return None
    user = first.get("user")
    user_id = user.get("id") if isinstance(user, dict) else None
    return user_id if isinstance(user_id, str) and user_id else None


def plan_album(
    photos: Iterable[MirrorPhoto],
    members: frozenset[str],
    asset_ids: Mapping[str, frozenset[str]],
    exported: frozenset[str],
) -> PhotoCounts:
    """Count the photos of one album; a photo is there only when all its visible files are."""
    counts: Counter[str] = Counter()
    for photo in photos:
        files = asset_ids.get(photo.uuid, frozenset())
        if files and files <= members:
            counts["already_there"] += 1
        elif photo.hidden:
            counts["hidden"] += 1
        elif photo.uuid not in exported:
            counts["not_exported"] += 1
        elif not files:
            counts["not_in_immich"] += 1
        else:
            counts["to_add"] += 1
    return PhotoCounts(**counts)


def plan_mirror(
    inputs: MirrorInputs,
    client: ImmichClient,
    assets: Iterable[dict[str, Any]],
    *,
    now_ts: float,
) -> MirrorResult:
    """Compare Photos with Immich using read requests only; `assets` is one scan of the library.

    A low match rate blocks the plan before any album is requested.
    """
    asset_map = build_asset_map(assets, inputs.index, inputs.external_root)
    reason = asset_map.blocked_reason
    plan = None if reason is not None else _plan_albums(inputs, client, asset_map)
    return MirrorResult(
        prefix=inputs.prefix,
        checked_at=now_ts,
        snapshot_age_seconds=inputs.snapshot_age_seconds,
        photos_without_album_details=sum(
            photo.album_ids is None for photo in inputs.snapshot.photos
        ),
        live_assets=asset_map.live_count,
        matched_assets=asset_map.matched_count,
        match_rate=asset_map.match_rate,
        reason=reason,
        immich_requests=client.stats.requests,
        immich_retries=client.stats.retries,
        plan=plan,
    )


def _plan_albums(inputs: MirrorInputs, client: ImmichClient, asset_map: AssetMap) -> MirrorPlan:
    selection = select_albums(
        inputs.snapshot, prefix=inputs.prefix, ledger=inputs.ledger, recorded=inputs.recorded
    )
    matches = match_albums(
        selection.albums,
        client.list_owned_albums(),
        only_owned=client.server_version is not None,
        owner_ids=asset_map.owner_ids,
    )
    exported = inputs.index.uuids
    plans: list[AlbumPlan] = []
    use_search = False
    for name, photos in selection.albums.items():
        if name in matches.ambiguous:
            continue
        members: frozenset[str] = frozenset()
        verified = True
        album = matches.existing.get(name)
        if album is not None:
            found, verified, use_search = fetch_album_assets(
                client, album, use_search=use_search, page_size=inputs.page_size
            )
            members = frozenset(str(asset.get("id", "")) for asset in found)
        counts = plan_album(photos, members, asset_map.asset_ids, exported)
        plans.append(AlbumPlan(name, album is not None, counts, verified))
    skipped = {**selection.skipped, AMBIGUOUS_IN_IMMICH: len(matches.ambiguous)}
    return MirrorPlan(albums=tuple(plans), skipped=skipped)


def save_mirror_summary(state_dir: Path, result: MirrorResult) -> None:
    """Save the counts (mode 0600).

    Like `remote_probe.json` this is a report: nothing plans from it, so a dry run may write it.
    """
    with PinnedDir(state_dir) as pinned:
        content = json.dumps(result.summary(), indent=2, sort_keys=True)
        pinned.write_atomic(FORWARD_MIRROR_FILE, content, mode=0o600)
