"""Deterministic synthetic dataset for CloudAlbumSync demos, MCP sandbox, and tests."""

from __future__ import annotations

from .models import HealthLayerStatus, HealthReport

SANDBOX_PROBLEMS: tuple[dict[str, object], ...] = (
    {
        "uuid": "00000000-0000-4000-8000-000000000101",
        "strikes": 2,
        "quarantined": False,
        "last_error": "simulated network timeout on large video download",
    },
)

SANDBOX_LEDGER: tuple[dict[str, object], ...] = (
    {
        "uuid": "00000000-0000-4000-8000-000000000001",
        "op_hash": "a1b2c3d4e5f60718",
        "status": "confirmed_in_sqlite",
        "albums_added": ["Immich/Trips"],
        "keywords_added": ["immich:landscape"],
        "favorite": True,
    },
    {
        "uuid": "00000000-0000-4000-8000-000000000002",
        "op_hash": "18f6e5d4c3b2a107",
        "status": "pending_sqlite_visibility",
        "albums_added": ["Immich/Favorites"],
        "keywords_added": [],
        "favorite": False,
    },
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
