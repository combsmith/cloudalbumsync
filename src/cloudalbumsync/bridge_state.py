"""Saved bridge state: last full Immich sweep, asset watermark, and cached album membership.

A full sweep reads every album and asset and plans removals. An incremental tick in between reads
only the albums whose list entry changed and the assets updated since the watermark, and never
plans removals (ADR-0005).
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from .exceptions import UnsafePathError
from .ledger import ProvenanceLedger
from .models import AppConfig

BRIDGE_STATE_FILE = "bridge_sync_state.json"
STATE_VERSION = 1
SECONDS_PER_HOUR = 3600
# An asset can become visible after newer ones: its transaction committed late, or it was edited
# while a long scan was already past its page. Asking again for a few assets is harmless.
WATERMARK_OVERLAP = timedelta(minutes=10)

SweepKind = Literal["full", "incremental"]
# (updatedAt, assetCount, lastModifiedAssetTimestamp). All three are needed: removing assets from
# an album does not move `updatedAt`, and a removal plus an addition keeps `assetCount`.
AlbumStamp = tuple[str, int, str | None]


@dataclass(frozen=True)
class CachedAlbum:
    """Verified membership of one album, valid while the album list still shows `stamp`."""

    stamp: AlbumStamp
    asset_ids: tuple[str, ...]


@dataclass(frozen=True)
class BridgeSyncState:
    """Contents of `bridge_sync_state.json`; albums are keyed by Immich album id."""

    last_full_sync_at: float
    fingerprint: str
    albums: Mapping[str, CachedAlbum]
    asset_watermark: str | None = None  # newest asset `updatedAt` returned by Immich


@dataclass
class AlbumCache:
    """Membership known before a run, and what that run read or reused.

    `known` is empty on a full sweep. `complete` is set once albums and assets were all read.
    `added` collects the assets, by id, that `known` did not list in an album read by this run;
    it is None on a full sweep, which reads every asset anyway.
    """

    known: Mapping[str, CachedAlbum] = field(default_factory=dict)
    current: dict[str, CachedAlbum] = field(default_factory=dict)
    complete: bool = False
    added: dict[str, dict[str, Any]] | None = None

    def lookup(self, album_id: str, stamp: AlbumStamp | None) -> CachedAlbum | None:
        cached = self.known.get(album_id)
        return cached if cached is not None and cached.stamp == stamp else None

    def note_added(self, album_id: str, assets: list[dict[str, Any]]) -> None:
        """Remember which `assets` of a freshly read album were not cached as its members."""
        if self.added is None:
            return
        cached = self.known.get(album_id)
        before = frozenset(cached.asset_ids if cached is not None else ())
        for asset in assets:
            asset_id = str(asset.get("id", ""))
            if asset_id not in before:
                self.added[asset_id] = asset


def parse_updated_at(raw: object) -> datetime | None:
    """Parse an Immich timestamp to UTC, or None if it cannot serve as a watermark."""
    if not isinstance(raw, str):
        return None
    try:
        moment = datetime.fromisoformat(raw)
        # Without an offset the time is ambiguous; before 1970 it is not a real edit.
        return moment.astimezone(UTC) if moment.tzinfo and moment.year >= 1970 else None
    except (ValueError, OverflowError):
        return None


def format_updated_at(moment: datetime) -> str:
    """Write a UTC time the way Immich does; dropping microseconds only widens the overlap."""
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def album_stamp(album: Mapping[str, Any]) -> AlbumStamp | None:
    """Return the change fields of an album list entry, or None if they cannot be relied on."""
    return _parse_stamp(
        album.get("updatedAt"), album.get("assetCount"), album.get("lastModifiedAssetTimestamp")
    )


def _parse_stamp(updated_at: object, count: object, last_modified: object) -> AlbumStamp | None:
    if not isinstance(updated_at, str) or not updated_at:
        return None
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        return None
    if last_modified is not None and not isinstance(last_modified, str):
        return None
    return updated_at, count, last_modified


def config_fingerprint(config: AppConfig) -> str:
    """Hash the settings that decide what a sweep plans; a change makes the next run full."""
    raw = json.dumps(
        {
            "url": config.immich.url,
            "external_root": config.immich.external_root,
            "album_prefixes": sorted(config.photos.managed_album_prefixes),
            "keyword_prefixes": sorted(config.photos.managed_keyword_prefixes),
            "protected_albums": sorted(config.photos.protected_albums),
            "conflict_policy": config.photos.conflict_policy,
            "nested_album_folders": config.photos.nested_album_folders,
        },
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def decide_sweep(
    state: BridgeSyncState | None,
    *,
    fingerprint: str,
    interval_hours: int,
    now: float,
    force: bool = False,
) -> SweepKind:
    """Decide whether this run reads everything; `state` is None when none is usable."""
    if force or interval_hours == 0 or state is None or state.fingerprint != fingerprint:
        return "full"
    if state.asset_watermark is None:
        return "full"
    age = now - state.last_full_sync_at
    return "incremental" if 0 <= age <= interval_hours * SECONDS_PER_HOUR else "full"


def load_bridge_state(ledger: ProvenanceLedger) -> BridgeSyncState | None:
    """Read the saved state, or None when it is missing, unreadable, malformed or outdated."""
    try:
        return _parse_state(ledger.load_json_state(BRIDGE_STATE_FILE, None))
    except (OSError, ValueError, OverflowError, RecursionError, UnsafePathError):
        return None


def _parse_state(raw: object) -> BridgeSyncState | None:
    if not isinstance(raw, dict):
        return None
    version, last_full = raw.get("version"), raw.get("last_full_sync_at")
    fingerprint, raw_albums = raw.get("fingerprint"), raw.get("albums")
    watermark = raw.get("asset_watermark")
    if (
        isinstance(version, bool)
        or version != STATE_VERSION
        or not isinstance(last_full, (int, float))
        or isinstance(last_full, bool)
        or not math.isfinite(last_full)
        or not isinstance(fingerprint, str)
        or not isinstance(raw_albums, dict)
        or (watermark is not None and parse_updated_at(watermark) is None)
    ):
        return None
    albums: dict[str, CachedAlbum] = {}
    for album_id, raw_album in raw_albums.items():
        album = _parse_album(raw_album)
        if album is None:
            return None
        albums[album_id] = album
    return BridgeSyncState(float(last_full), fingerprint, albums, watermark)


def _parse_album(raw: object) -> CachedAlbum | None:
    if not isinstance(raw, dict):
        return None
    stamp = _parse_stamp(
        raw.get("updated_at"), raw.get("asset_count"), raw.get("last_modified_asset_timestamp")
    )
    asset_ids = raw.get("asset_ids")
    if stamp is None or not isinstance(asset_ids, list):
        return None
    if not all(isinstance(asset_id, str) for asset_id in asset_ids):
        return None
    return CachedAlbum(stamp, tuple(asset_ids))


def save_bridge_state(ledger: ProvenanceLedger, state: BridgeSyncState) -> None:
    """Atomically replace the saved state (mode 0600)."""
    albums = {
        album_id: {
            "updated_at": album.stamp[0],
            "asset_count": album.stamp[1],
            "last_modified_asset_timestamp": album.stamp[2],
            "asset_ids": list(album.asset_ids),
        }
        for album_id, album in state.albums.items()
    }
    ledger.save_json_state(
        BRIDGE_STATE_FILE,
        {
            "version": STATE_VERSION,
            "last_full_sync_at": state.last_full_sync_at,
            "fingerprint": state.fingerprint,
            "albums": albums,
            "asset_watermark": state.asset_watermark,
        },
    )


@dataclass
class Sweep:
    """One `immich_api` run: what it reads, and the state to save if it succeeds."""

    kind: SweepKind
    started_at: float
    last_full_sync_at: float
    fingerprint: str
    cache: AlbumCache
    updated_since: str | None = None  # changed-since condition of an incremental tick
    newest: datetime | None = None  # watermark to save

    @classmethod
    def full(cls, started_at: float, fingerprint: str) -> Sweep:
        # The start time counts: a change made in Immich while the sweep runs may be missed.
        return cls("full", started_at, started_at, fingerprint, AlbumCache())

    @property
    def is_full(self) -> bool:
        return self.kind == "full"

    def make_full(self) -> None:
        """Turn an incremental tick into a full sweep. Call before anything was read."""
        self.kind = "full"
        self.last_full_sync_at = self.started_at
        self.cache = AlbumCache()
        self.updated_since = self.newest = None

    def observe(self, asset: Mapping[str, Any]) -> None:
        """Advance the watermark to the `updatedAt` of an asset that the asset search returned."""
        moment = parse_updated_at(asset.get("updatedAt"))
        if moment is not None and (self.newest is None or moment > self.newest):
            self.newest = moment

    def save(self, ledger: ProvenanceLedger) -> None:
        """Save the state. Call only after write-back and removals finished without an error."""
        watermark = None if self.newest is None else format_updated_at(self.newest)
        state = BridgeSyncState(
            self.last_full_sync_at, self.fingerprint, self.cache.current, watermark
        )
        save_bridge_state(ledger, state)


def plan_sweep(
    config: AppConfig, ledger: ProvenanceLedger, *, now: float, force: bool = False
) -> Sweep:
    """Decide the kind of this run from the saved state, without writing anything."""
    state = load_bridge_state(ledger)
    fingerprint = config_fingerprint(config)
    kind = decide_sweep(
        state,
        fingerprint=fingerprint,
        interval_hours=config.immich.full_reconcile_interval_hours,
        now=now,
        force=force,
    )
    watermark = None if state is None else parse_updated_at(state.asset_watermark)
    if state is None or watermark is None or kind == "full":
        return Sweep.full(now, fingerprint)
    return Sweep(
        kind,
        started_at=now,
        last_full_sync_at=state.last_full_sync_at,
        fingerprint=fingerprint,
        cache=AlbumCache(known=state.albums, added={}),
        updated_since=format_updated_at(watermark - WATERMARK_OVERLAP),
        newest=watermark,
    )
