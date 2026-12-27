"""Deterministic synthetic dataset for CloudAlbumSync demos, MCP sandbox, and tests."""

from __future__ import annotations

from dataclasses import asdict, replace
from typing import Any

from .album_paths import AlbumPath
from .archive_manifest import ArchiveManifest, AssetMetadata, ManifestAsset
from .deleted_photos import evaluate_deleted
from .hidden_photos import evaluate_exposure
from .models import (
    HealthLayerStatus,
    HealthReport,
    LedgerEntry,
    PhotoSnapshotItem,
    PhotoVisibility,
    ProblemAssetRecord,
)
from .restore_check import FileCheck, RestoreReport, compare_archive, count_sidecars

SANDBOX_PROBLEMS: tuple[dict[str, object], ...] = (
    ProblemAssetRecord(
        uuid="00000000-0000-4000-8000-000000000101",
        strikes=2,
        first_failed_at=1_700_000_000.0,
        next_retry_at=1_700_021_600.0,
        quarantined=False,
        last_error="simulated network timeout on large video download",
    ).to_dict(),
)

SANDBOX_LEDGER: tuple[dict[str, object], ...] = (
    LedgerEntry(
        uuid="00000000-0000-4000-8000-000000000001",
        op_hash="a1b2c3d4e5f60718",
        status="confirmed_in_sqlite",
        timestamp=1_700_000_100.0,
        albums_added=("Immich/Trips",),
        album_ids={"Immich/Trips": "ALBUM-ID-1"},
        keywords_added=("immich:landscape",),
        favorite=True,
        watermark=1_700_000_200.0,
        missed_cycles=0,
    ).to_dict(),
    LedgerEntry(
        uuid="00000000-0000-4000-8000-000000000002",
        op_hash="18f6e5d4c3b2a107",
        status="pending_sqlite_visibility",
        timestamp=1_700_000_300.0,
        albums_added=("Immich/Favorites",),
        album_ids={"Immich/Favorites": "ALBUM-ID-2"},
        keywords_added=(),
        favorite=False,
        watermark=1_700_000_200.0,
        missed_cycles=0,
    ).to_dict(),
)

SANDBOX_PROFILE_STATES: tuple[dict[str, str], ...] = (
    {"name": "default", "overall": "ok"},
    {"name": "archive", "overall": "ok"},
)

_RESTORE_UUIDS = tuple(f"00000000-0000-4000-8000-{number:012d}" for number in range(201, 209))
_ALPS = AlbumPath(("Immich", "Travel"), "2026-Alps")
_PETS = AlbumPath((), "Pets")


def _archived(
    index: int, *relpaths: str, metadata: AssetMetadata | None, in_library: bool = True
) -> ManifestAsset:
    return ManifestAsset(
        uuid=_RESTORE_UUIDS[index],
        relpaths=relpaths,
        apple_mod_ts=1_700_000_000.0,
        metadata_sig="0123456789abcdef0123456789abcdef",
        metadata=metadata,
        in_library=in_library,
    )


SANDBOX_MANIFEST = ArchiveManifest(
    library_uuid="00000000-0000-4000-8000-000000000200",
    generated_at=1_700_000_000.0,
    assets=(
        _archived(  # complete
            0,
            "2026/12/20/IMG_0001_00000000.HEIC",
            "2026/12/20/IMG_0001_00000000.HEIC.xmp",
            metadata=AssetMetadata((_ALPS,), ("mountain", "snow"), True),
        ),
        _archived(  # video file missing, album in another folder
            1,
            "2026/12/20/IMG_0002_00000000.HEIC",
            "2026/12/20/IMG_0002_00000000.HEIC.xmp",
            "2026/12/20/IMG_0002_00000000.MOV",
            metadata=AssetMetadata((AlbumPath((), "2026-Alps"),), ("snow",), False),
        ),
        _archived(  # albums, keywords and favorite unknown, but the sidecar was read
            2,
            "2026/12/21/IMG_0003_00000000.JPG",
            "2026/12/21/IMG_0003_00000000.JPG.xmp",
            metadata=None,
        ),
        _archived(  # the NAS gave no answer about the sidecar
            3,
            "2026/12/21/IMG_0004_00000000.JPG",
            "2026/12/21/IMG_0004_00000000.JPG.xmp",
            metadata=AssetMetadata((_PETS,), ("dog",), False),
        ),
        _archived(  # no longer in the library
            4,
            "2026/12/22/IMG_0005_00000000.JPG",
            metadata=AssetMetadata((_PETS,), (), True),
            in_library=False,
        ),
        _archived(  # exported without a sidecar
            6,
            "2026/12/23/IMG_0007_00000000.JPG",
            metadata=AssetMetadata((_PETS,), ("dog",), False),
        ),
        _archived(  # the sidecar is damaged
            7,
            "2026/12/23/IMG_0008_00000000.JPG",
            "2026/12/23/IMG_0008_00000000.JPG.xmp",
            metadata=AssetMetadata((_PETS,), ("garden",), False),
        ),
    ),
)

_SANDBOX_FILES = FileCheck(
    present=frozenset(
        {
            "2026/12/20/IMG_0001_00000000.HEIC",
            "2026/12/20/IMG_0001_00000000.HEIC.xmp",
            "2026/12/20/IMG_0002_00000000.HEIC",
            "2026/12/20/IMG_0002_00000000.HEIC.xmp",
            "2026/12/21/IMG_0003_00000000.JPG",
            "2026/12/21/IMG_0003_00000000.JPG.xmp",
            "2026/12/21/IMG_0004_00000000.JPG",
            "2026/12/22/IMG_0005_00000000.JPG",
            "2026/12/23/IMG_0007_00000000.JPG",
            "2026/12/23/IMG_0008_00000000.JPG",
            "2026/12/23/IMG_0008_00000000.JPG.xmp",
        }
    ),
    missing=frozenset({"2026/12/20/IMG_0002_00000000.MOV"}),
)

_SANDBOX_SIDECARS: dict[str, tuple[str, ...]] = {
    "2026/12/20/IMG_0001_00000000.HEIC.xmp": ("mountain", "snow"),
    "2026/12/20/IMG_0002_00000000.HEIC.xmp": ("snow",),
    "2026/12/21/IMG_0003_00000000.JPG.xmp": ("dog",),
}
_SANDBOX_UNREADABLE = frozenset({"2026/12/23/IMG_0008_00000000.JPG.xmp"})


def _live(
    index: int, filename: str, *albums: AlbumPath, keywords: tuple[str, ...], favorite: bool
) -> PhotoSnapshotItem:
    return PhotoSnapshotItem(
        uuid=_RESTORE_UUIDS[index],
        original_filename=filename,
        date="2026-12-20T12:00:00+00:00",
        albums=tuple(album.title for album in albums),
        keywords=keywords,
        favorite=favorite,
        album_paths=tuple((*album.folders, album.title) for album in albums),
    )


_SANDBOX_PHOTOS = (
    _live(0, "IMG_0001.HEIC", _ALPS, keywords=("mountain", "snow"), favorite=True),
    _live(1, "IMG_0002.HEIC", _ALPS, keywords=("snow",), favorite=False),
    _live(2, "IMG_0003.JPG", _PETS, keywords=("beach", "dog"), favorite=True),
    _live(3, "IMG_0004.JPG", _PETS, keywords=("dog", "garden"), favorite=False),
    _live(5, "IMG_0006.JPG", _PETS, keywords=("dog",), favorite=False),  # not archived yet
    _live(6, "IMG_0007.JPG", _PETS, keywords=("dog",), favorite=False),
    _live(7, "IMG_0008.JPG", _PETS, keywords=("garden",), favorite=False),
)


def sandbox_restore_report() -> RestoreReport:
    """Compare the made-up archive with the made-up library; the result is always the same."""
    live = {photo.uuid: photo for photo in _SANDBOX_PHOTOS}
    data = (SANDBOX_MANIFEST, _SANDBOX_FILES, _SANDBOX_SIDECARS)
    report = compare_archive(*data, live, unreadable=_SANDBOX_UNREADABLE)
    return replace(report, sidecars=count_sidecars(*data, _SANDBOX_UNREADABLE), sandbox=True)


def _stack_record(photo: int, suffix: str, **fields: Any) -> dict[str, Any]:
    """Return one synthetic bridge record of the photo with number `photo`."""
    return {
        "uuid": f"00000000-0000-4000-8000-{photo:012d}",
        "asset_id": f"asset-{photo}{suffix}",
        "originalPath": f"/ext/2026/IMG_{photo:04d}{suffix}",
        "updatedAt": "2026-12-23T00:00:00.000Z",
        "favorite": False,
        "isEdited": False,
        "visibility": "timeline",
        "ownerId": "owner-1",
    } | fields


# One photo of each stack kind, then one for each reason to skip a photo.
SANDBOX_STACK_RECORDS: tuple[dict[str, Any], ...] = (
    _stack_record(201, ".heic"),
    _stack_record(201, "_edited.jpeg"),
    _stack_record(202, ".jpeg"),
    _stack_record(202, ".dng"),
    _stack_record(203, ".jpeg"),
    _stack_record(203, ".dng"),
    _stack_record(203, "_edited.jpeg"),
    _stack_record(204, ".heic"),
    _stack_record(204, ".jpeg"),
    _stack_record(205, ".heic"),  # already stacked
    _stack_record(205, "_edited.jpeg"),
    _stack_record(206, ".heic"),
    _stack_record(206, "_edited.jpeg", ownerId="owner-2"),
    _stack_record(207, ".heic"),
    _stack_record(207, "_edited.jpeg", favorite=True),
)
SANDBOX_UNSTACKED_IDS: frozenset[str] = frozenset(
    rec["asset_id"]
    for rec in SANDBOX_STACK_RECORDS
    if rec["asset_id"] not in ("asset-205.heic", "asset-205_edited.jpeg")
)


_HIDDEN_UUIDS = tuple(f"00000000-0000-4000-8000-{number:012d}" for number in range(301, 305))
_VISIBLE_UUID = "00000000-0000-4000-8000-000000000305"
# The last hidden photo is not exported yet, and the third is not in Immich yet.
_HIDDEN_EXPORTED = frozenset({*_HIDDEN_UUIDS[:3], _VISIBLE_UUID})
_HIDDEN_RECORDS: tuple[dict[str, Any], ...] = (
    {"uuid": _HIDDEN_UUIDS[0], "visibility": "timeline"},
    {"uuid": _HIDDEN_UUIDS[0], "visibility": "hidden"},  # video half of a Live Photo
    {"uuid": _HIDDEN_UUIDS[1], "visibility": "archive"},
    {"uuid": _VISIBLE_UUID, "visibility": "timeline"},
)


def _sandbox_hidden_exposure() -> dict[str, Any]:
    exposure = evaluate_exposure(frozenset(_HIDDEN_UUIDS), _HIDDEN_EXPORTED, _HIDDEN_RECORDS)
    return exposure.to_check(snapshot_age_seconds=5400)


_GONE_UUIDS = tuple(f"00000000-0000-4000-8000-{number:012d}" for number in range(401, 404))
# The last deleted photo is archived on the NAS but not in Immich.
_GONE_EXPORTED = frozenset({*_GONE_UUIDS, _VISIBLE_UUID})
_GONE_RECORDS: tuple[dict[str, Any], ...] = (
    {"uuid": _GONE_UUIDS[0], "visibility": "timeline"},
    {"uuid": _GONE_UUIDS[0], "visibility": "hidden"},  # video half of a Live Photo
    {"uuid": _GONE_UUIDS[1], "visibility": "archive"},
    {"uuid": _VISIBLE_UUID, "visibility": "timeline"},
)


def _sandbox_deleted_exposure() -> dict[str, Any]:
    exposure = evaluate_deleted(frozenset(_GONE_UUIDS), _GONE_EXPORTED, _GONE_RECORDS)
    return exposure.to_check(snapshot_age_seconds=5400)


_SANDBOX_DELAY = PhotoVisibility(
    measured_photos=12,
    median_delay_seconds=80_640.0,  # 22.4 hours, typical of Immich's daily scan
    not_seen_photos=0,
    oldest_not_seen_seconds=None,
)
# Five minutes before the report, whatever its time.
_SANDBOX_SCAN: dict[str, Any] = {"outcome": "queued", "age_seconds": 300.0}


def sandbox_health_report(now_ts: float) -> HealthReport:
    """Return a deterministic four-layer sandbox health report anchored to `now_ts`."""
    return HealthReport(
        overall="ok",
        generated_at=now_ts,
        sandbox=True,
        layers=(
            HealthLayerStatus(
                layer="spool",
                status="ok",
                summary="APFS spool 1.4 GiB / 25.0 GiB (free 180.0 GiB); 1 cooling-down UUID",
                details={
                    "spool_gb": 1.4,
                    "free_gb": 180.0,
                    "problem_count": 1,
                    "quarantined_count": 0,
                },
            ),
            HealthLayerStatus(
                layer="transfer",
                status="ok",
                summary=(
                    "Last NAS transfer succeeded; 4,820 synced asset signatures; DR backup current"
                ),
                details={"synced_count": 4820, "db_backup_fresh": True},
            ),
            HealthLayerStatus(
                layer="bridge",
                status="ok",
                summary=(
                    "immich_api mode healthy; 2 recent ledger entries; 0 quarantined ops; "
                    "scan request: queued, 5 min ago; new photos visible in Immich after 22.4 h"
                ),
                details={
                    "mode": "immich_api",
                    "match_rate": 1.0,
                    "ledger_entries": 2,
                    "new_photo_delay": asdict(_SANDBOX_DELAY),
                    "last_scan_request": dict(_SANDBOX_SCAN),
                },
            ),
            HealthLayerStatus(
                layer="freshness",
                status="ok",
                summary="End-to-end sync completed 1.5h ago; run lock idle",
                details={"lock_held": False, "last_sync_age_hours": 1.5},
            ),
        ),
        checks={
            "sandbox_mode": True,
            "photos_sqlite_canary": "ok",
            "tcc_full_disk_access": "ok",
            "tcc_automation": "ok",
            "immich_sample_match_rate": 1.0,
            "last_scan_request": dict(_SANDBOX_SCAN),
            "hidden_exposure": _sandbox_hidden_exposure(),
            "deleted_exposure": _sandbox_deleted_exposure(),
        },
    )
