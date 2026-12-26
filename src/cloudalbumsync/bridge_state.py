"""Saved bridge state: when the last full Immich sweep ran, and cached album membership.

A full sweep reads every album and plans removals. An incremental tick in between reads only the
albums whose list entry changed and never plans removals.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from .exceptions import UnsafePathError
from .ledger import ProvenanceLedger
from .models import AppConfig

BRIDGE_STATE_FILE = "bridge_sync_state.json"
STATE_VERSION = 1
SECONDS_PER_HOUR = 3600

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


@dataclass
class AlbumCache:
    """Membership known before a run, and what that run read or reused.

    `known` is empty on a full sweep. `complete` is set once albums and assets were all read.
    """

    known: Mapping[str, CachedAlbum] = field(default_factory=dict)
    current: dict[str, CachedAlbum] = field(default_factory=dict)
    complete: bool = False

    def lookup(self, album_id: str, stamp: AlbumStamp | None) -> CachedAlbum | None:
        cached = self.known.get(album_id)
        return cached if cached is not None and cached.stamp == stamp else None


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
    """Hash the settings that decide what a sweep covers; a change makes the next run full."""
    raw = json.dumps(
        {
            "url": config.immich.url,
            "external_root": config.immich.external_root,
            "album_prefixes": sorted(config.photos.managed_album_prefixes),
            "keyword_prefixes": sorted(config.photos.managed_keyword_prefixes),
            "protected_albums": sorted(config.photos.protected_albums),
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
    if (
        isinstance(version, bool)
        or version != STATE_VERSION
        or not isinstance(last_full, (int, float))
        or isinstance(last_full, bool)
        or not math.isfinite(last_full)
        or not isinstance(fingerprint, str)
        or not isinstance(raw_albums, dict)
    ):
        return None
    albums: dict[str, CachedAlbum] = {}
    for album_id, raw_album in raw_albums.items():
        album = _parse_album(raw_album)
        if album is None:
            return None
        albums[album_id] = album
    return BridgeSyncState(float(last_full), fingerprint, albums)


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
        },
    )


@dataclass(frozen=True)
class Sweep:
    """One `immich_api` run: its kind, its album cache, and the state to save if it succeeds."""

    kind: SweepKind
    last_full_sync_at: float
    fingerprint: str
    cache: AlbumCache

    @property
    def is_full(self) -> bool:
        return self.kind == "full"

    def save(self, ledger: ProvenanceLedger) -> None:
        """Save the state. Call only after write-back and removals finished without an error."""
        state = BridgeSyncState(self.last_full_sync_at, self.fingerprint, self.cache.current)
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
    if state is None or kind == "full":
        # The start time counts: a change made in Immich while the sweep runs may be missed.
        return Sweep("full", now, fingerprint, AlbumCache())
    return Sweep(kind, state.last_full_sync_at, fingerprint, AlbumCache(known=state.albums))
