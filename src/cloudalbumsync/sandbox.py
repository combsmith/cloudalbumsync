"""Deterministic synthetic dataset for CloudAlbumSync demos, MCP sandbox, and tests."""

from __future__ import annotations

from typing import Any

from .models import HealthLayerStatus, HealthReport, LedgerEntry, ProblemAssetRecord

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
                summary="immich_api mode healthy; 2 recent ledger entries; 0 quarantined ops",
                details={"mode": "immich_api", "match_rate": 1.0, "ledger_entries": 2},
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
        },
    )
