"""Command-line interface for CloudAlbumSync (`cloudalbumsync` / `cas`)."""

from __future__ import annotations

import argparse
import contextlib
import json
import sqlite3
import sys
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import asdict, fields, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_args

from ._safe_io import PinnedDir
from .album_paths import has_album_prefix
from .bridge_state import AlbumCache, CachedAlbum, Sweep, album_stamp, plan_sweep
from .canary import (
    check_osxphotos_cli,
    check_photos_automation_tcc,
    verify_photos_library_schema,
    verify_system_photo_library,
)
from .config import (
    DEFAULT_CONFIG_PATH,
    forward_mirror_settings,
    load_config,
    profile_init_command,
    render_default_config,
    render_profile_config,
)
from .credentials import resolve_config_api_key, resolve_heartbeat_url
from .deleted_photos import NO_MANIFEST
from .exceptions import (
    CloudAlbumSyncError,
    ConfigError,
    ImmichApiError,
    LockHeldError,
    UnsafePathError,
)
from .forward_mirror import (
    FORWARD_MIRROR_FILE,
    load_mirror_inputs,
    plan_mirror,
    save_mirror_summary,
)
from .health import (
    LAST_PROBE_CHECK,
    combined_overall,
    evaluate_health,
    evaluate_profiles,
    existing_profiles,
    open_dashboard,
    render_dashboard_html,
    render_swiftbar,
    render_swiftbar_profiles,
    run_doctor,
    write_dashboard,
)
from .heartbeat import (
    EXPORT_ATTEMPTS_EXHAUSTED,
    HEALTH_UNAVAILABLE,
    Failure,
    Heartbeat,
    HeartbeatCommand,
    HeartbeatStatus,
    PingResult,
    failure_for,
    send_heartbeat,
)
from .heartbeat_state import (
    HeartbeatRecord,
    clear_record,
    discard_unsent,
    load_record,
    record_file,
    save_record,
)
from .hidden_photos import EXPOSED
from .immich import (
    OFFLINE_PAGE_SIZE,
    ExportDbPathIndex,
    ImmichClient,
    ImmichRequestStats,
    fetch_album_assets,
    iter_external_assets,
    record_immich_canary,
    strip_external_root,
)
from .launchd import (
    cas_command_prefix,
    install_and_record_identity,
    installed_agent_profiles,
    launchd_status,
    render_launchd_plists,
    start_flush_agent,
    uninstall_all_launchd_agents,
    uninstall_launchd_agents,
)
from .ledger import ProvenanceLedger
from .legacy_import import MigrateInputs, run_migrate
from .library_scan import request_scan_after_transfer
from .lock import RunLock, RunSlot
from .menubar_app import (
    install_menubar_app,
    menubar_status,
    render_menubar_status,
    uninstall_menubar_app,
)
from .models import (
    AppConfig,
    BridgeRunResult,
    HealthReport,
    LibraryChanges,
    SpoolRunResult,
    TransferRunResult,
)
from .notify import send_notification
from .pause import DEFAULT_PAUSE_HOURS, clear_pause, save_pause
from .people import count_people
from .photos_jxa import (
    apply_jxa_batches,
    load_saved_snapshot,
    load_shared_library_flags,
    refresh_photos_snapshot,
    run_photokit_removals,
    snapshot_watermark,
)
from .profiles import (
    check_isolation,
    config_label,
    list_profiles,
    profile_config_path,
    profile_from_config_path,
)
from .queue_sync import fetch_jsonl_queue_records, push_queue_companions
from .reconciler import has_valid_name_lists, reconcile_operations
from .remote_probe import load_saved_probe, probe_remote, save_probe
from .restore_check import render_report
from .restore_verify import verify_archive
from .run_gate import (
    AUTOMATIC_HOLD_STATUSES,
    EXPORT_HOLD_FILE,
    HELD_STATUSES,
    SKIPPED_BUSY,
    RunGate,
    clear_export_hold,
    evaluate_run_gate,
    save_export_hold,
)
from .sandbox import SANDBOX_STACK_RECORDS, SANDBOX_UNSTACKED_IDS, sandbox_restore_report
from .sanitizers import redact_sensitive_text, terminal_safe_text
from .schema_fingerprint import render_schema_fingerprint
from .setup_wizard import FinalChecks, run_setup
from .spool import run_spool_export
from .stacks import StackKind, plan_stacks
from .sync_db import SyncStateStore, load_current_signatures
from .tcc_identity import BaselineStatus, check_identity, load_baseline, record_baseline
from .transfer import read_local_manifest, run_transfer

_PAUSABLE_COMMANDS = ("sync", "export", "flush")
# Export results that end a recorded hold: the export made all the progress one run allows.
_HOLD_CLEARING_STATUSES = frozenset({"ok", "capped_runtime"})
_HEARTBEAT_COMMANDS: tuple[HeartbeatCommand, ...] = ("sync", "flush")
_BRIDGE_COMMANDS = ("sync", "flush", "bridge")
_MATCHED_NOTHING_WARNING = (
    "The Immich scan matched no assets although export.db has entries, so nothing was "
    "planned; check immich.external_root and that Immich has scanned the library."
)
_PROBE_HELP = (
    "Also run a read-only SSH probe of the NAS "
    "(reachability, marker, free space, sample of archived files)."
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cas",
        description="CloudAlbumSync — macOS Photos Library to NAS & Immich Sync",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--config", type=Path, default=None, help="Explicit config YAML path.")
    source.add_argument(
        "--profile",
        default=None,
        metavar="NAME",
        help="Named profile (~/.config/cloudalbumsync/profiles/NAME.yaml).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init_p = sub.add_parser("init", help="Write starter config YAML (mode 0600).")
    init_p.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Path to write instead of the default config; not allowed with --profile.",
    )

    setup_p = sub.add_parser(
        "setup",
        help="Ask for each setting, write the config and secrets files, then test the setup.",
    )
    setup_p.add_argument(
        "--answers",
        type=Path,
        default=None,
        help="YAML answers file for unattended setup (the API key is never read from it).",
    )

    migrate_p = sub.add_parser(
        "migrate", help="Import the state of an existing osxphotos export and metadata bridge."
    )
    for flag, help_text in (
        ("--export-db", "osxphotos export database; copied to state_dir unless it is there."),
        ("--dedup-uuids", "UUIDs never to export because their content is archived, one per line."),
        ("--problem-uuids", "UUIDs that stall the export, one per line."),
        ("--snapshot-jsonl", "Photos metadata snapshot, one JSON object per photo."),
        ("--bridge-writes-jsonl", "Log of albums and keywords that the old bridge added."),
    ):
        migrate_p.add_argument(flag, type=Path, default=None, metavar="PATH", help=help_text)
    migrate_p.add_argument(
        "--dry-run", action="store_true", help="Read everything and print the counts only."
    )

    for name, help_text in (
        ("sync", "Run Phase 1 spool -> Phase 2 transfer -> Phase 3 bridge."),
        ("export", "Run Phase 1 local APFS spool export only."),
        ("transfer", "Run Phase 2 NAS rsync + skip-list-before-prune only."),
        ("flush", "Silent reconnect drain + opportune bridge tick."),
        ("bridge", "Run Phase 3 metadata reconciliation and write-back."),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--dry-run", action="store_true")
        if name in _PAUSABLE_COMMANDS:
            p.add_argument(
                "--ignore-pause",
                action="store_true",
                help="Run despite `cas pause` or the power and network policies; "
                "the saved pause is kept.",
            )
        if name in _BRIDGE_COMMANDS:
            p.add_argument(
                "--full-reconcile",
                action="store_true",
                help="Reread every Immich album now and apply album removals (immich_api mode).",
            )
        if name == "bridge":
            p.add_argument(
                "--plan-stacks",
                action="store_true",
                help="Only count the photos that Immich shows more than once; changes nothing.",
            )
            p.add_argument(
                "--plan-people",
                action="store_true",
                help="Only count the named people in Apple Photos and Immich; changes nothing.",
            )
            p.add_argument(
                "--sandbox",
                action="store_true",
                help="With --plan-stacks: use synthetic data, without a config file or network.",
            )
            p.add_argument(
                "--forward-albums",
                action="store_true",
                help="Show which Immich albums a mirror of your Photos albums would create and "
                "fill, instead of running the bridge (only with --dry-run).",
            )

    pause_p = sub.add_parser("pause", help="Save a pause (4 hours unless told otherwise).")
    length = pause_p.add_mutually_exclusive_group()
    length.add_argument("--hours", type=float, default=DEFAULT_PAUSE_HOURS, metavar="N")
    length.add_argument("--indefinite", action="store_true", help="Pause until `cas resume`.")
    pause_p.add_argument("--reason", default="", metavar="TEXT", help="Note saved with the pause.")
    sub.add_parser("resume", help="Clear the saved pause.")

    prob = sub.add_parser("problems", help="Inspect or retry stalling/quarantined UUIDs.")
    prob_sub = prob.add_subparsers(dest="problems_cmd", required=True)
    prob_sub.add_parser("list", help="List problem assets.")
    retry = prob_sub.add_parser("retry", help="Clear problem strikes for retry.")
    retry.add_argument("--uuid", default=None)
    retry.add_argument("--all", action="store_true", dest="clear_all")

    stat_p = sub.add_parser("status", help="Show four-layer health status.")
    stat_p.add_argument("--json", action="store_true")
    stat_p.add_argument("--swiftbar", action="store_true")
    stat_p.add_argument("--html", type=Path, default=None)
    stat_p.add_argument("--sandbox", action="store_true")
    stat_p.add_argument("--probe-remote", action="store_true", help=_PROBE_HELP)
    stat_p.add_argument(
        "--all",
        action="store_true",
        dest="all_profiles",
        help="Show the default config and every named profile.",
    )

    sub.add_parser("dashboard", help="Write the HTML dashboard to state_dir and open it.")

    doc_p = sub.add_parser("doctor", help="Run diagnostic preflight checks.")
    doc_p.add_argument("--redact", action="store_true")
    doc_p.add_argument("--json", action="store_true")
    doc_p.add_argument("--probe-remote", action="store_true", help=_PROBE_HELP)
    doc_p.add_argument(
        "--probe-immich",
        action="store_true",
        help=(
            "Also ask Immich which account the configured API key belongs to and how many photos "
            "hidden in or deleted from Apple Photos it shows, and test the scan key if "
            "immich.scan_after_transfer is on."
        ),
    )
    doc_p.add_argument(
        "--schema-fingerprint",
        action="store_true",
        help="Print only the Photos database layout, without personal data, and run no checks.",
    )

    restore_p = sub.add_parser(
        "restore", help="Check what the archive on the NAS could restore; changes nothing."
    )
    restore_p.add_argument(
        "--verify", action="store_true", required=True, help="Compare only; nothing is restored."
    )
    restore_p.add_argument(
        "--sandbox", action="store_true", help="Use made-up data, without a config file or network."
    )
    restore_p.add_argument("--json", action="store_true", help="List every missing item as JSON.")

    ld = sub.add_parser(
        "launchd", help="Render, install, uninstall, or inspect LaunchAgents, or start a flush."
    )
    ld_sub = ld.add_subparsers(dest="launchd_cmd", required=True)
    for action in ("render", "install", "uninstall", "status"):
        ld_action = ld_sub.add_parser(action)
        if action in ("uninstall", "status"):
            ld_action.add_argument(
                "--all",
                action="store_true",
                dest="all_profiles",
                help="Act on the default config and every named profile, including deleted ones.",
            )
    ld_sub.add_parser(
        "run-flush", help="Start the flush LaunchAgent, or flush directly if it is not loaded."
    )

    mb = sub.add_parser("menubar", help="Install, uninstall, or inspect the native menu bar app.")
    mb_sub = mb.add_subparsers(dest="menubar_cmd", required=True)
    for action, help_text in (
        ("install", "Build CloudAlbumSync.app on this Mac and start it."),
        ("uninstall", "Remove CloudAlbumSync.app and its login agent."),
        ("status", "Show whether the app is installed, signed, and started at login."),
    ):
        mb_action = mb_sub.add_parser(action, help=help_text)
        mb_action.add_argument(
            "--app-dir",
            type=Path,
            default=None,
            metavar="PATH",
            help="Folder that holds the app (default: ~/Applications).",
        )
        if action == "install":
            mb_action.add_argument(
                "--no-login-agent",
                action="store_true",
                help="Only build the app; do not start it now or at login.",
            )
        if action == "status":
            mb_action.add_argument("--json", action="store_true")

    return parser


def _run_bridge_phase(
    config: AppConfig,
    *,
    dry_run: bool = False,
    full_reconcile: bool = False,
    now_ts: float | None = None,
) -> BridgeRunResult:
    if config.immich.mode == "disabled" or not config.photos.writeback_enabled:
        return BridgeRunResult(status="disabled")
    verify_system_photo_library(config.photos.library_path)
    check_photos_automation_tcc()

    ledger = ProvenanceLedger(
        config.state_dir,
        managed_album_prefixes=config.photos.managed_album_prefixes,
        managed_keyword_prefixes=config.photos.managed_keyword_prefixes,
        protected_albums=config.photos.protected_albums,
        folder_albums=config.photos.nested_album_folders,
    )
    if dry_run:
        # Plan against the last confirmed snapshot; never refresh or persist state in a dry run.
        snapshot, refreshed = ledger.load_confirmed_snapshot(), False
        tombstones_added = 0
        quarantined: set[str] = set()
        watermark = 0.0
    else:
        snapshot, refreshed, _changed = refresh_photos_snapshot(config)
        # Advances only when a genuinely new snapshot is written, never on cached reuse.
        watermark = snapshot_watermark(config.state_dir)
        tombstones_added, quarantined = ledger.reconcile_snapshot_confirmation(
            snapshot, watermark=watermark
        )
    sweep = None
    if config.immich.mode == "immich_api":
        now = time.time() if now_ts is None else now_ts
        sweep = plan_sweep(config, ledger, now=now, force=full_reconcile)
    stats = ImmichRequestStats()
    queue_warnings: list[str] = []
    asset_records, unverified_albums = _fetch_bridge_records(
        config,
        record_canary=not dry_run,
        stats=stats,
        sweep=sweep,
        dry_run=dry_run,
        warnings=queue_warnings,
    )
    if sweep is not None and not dry_run:
        # Before any Photos write: these photos are visible in Immich even if a write fails.
        _record_first_seen(config, asset_records, now_ts=now_ts)
    # Known only now: without a server version, fetching turns an incremental tick into a full one.
    incremental = sweep is not None and not sweep.is_full
    ops = reconcile_operations(
        asset_records,
        ledger=ledger,
        snapshot=snapshot,
        quarantined_ops=quarantined,
        conflict_policy=config.photos.conflict_policy,
        unverified_albums=unverified_albums,
        suppress_removals=incremental,
    )
    # An incremental tick without a changed asset is normal and says nothing about the library.
    matched_nothing = not incremental and _scan_matched_nothing(config, asset_records)
    warnings = (
        *_bridge_warnings(
            config,
            unverified_albums,
            matched_nothing=matched_nothing,
            malformed_records=sum(not has_valid_name_lists(rec) for rec in asset_records),
        ),
        *queue_warnings,
    )
    if dry_run:
        return BridgeRunResult(
            status="dry_run",
            ops_planned=len(ops),
            tombstones_added=tombstones_added,
            snapshot_refreshed=refreshed,
            warnings=warnings,
            immich_requests=stats.requests,
            immich_retries=stats.retries,
            immich_request_seconds=round(stats.seconds, 3),
            sweep=sweep.kind if sweep else None,
        )
    applied, missing = apply_jxa_batches(ops, config=config, ledger=ledger, watermark=watermark)
    removed = run_photokit_removals(ops, config=config, ledger=ledger)
    # A scan that matched nothing (Immich has not scanned the library yet, or the mount is gone)
    # evaluated no asset, so it must not count as a sweep and put the next one off by a day.
    # A full sweep with unverified albums must not be saved either; the cache is incomplete,
    # so the next run should retry as a full sweep to verify those albums and plan removals.
    if (
        sweep is not None
        and sweep.cache.complete
        and not matched_nothing
        and (incremental or not unverified_albums)
    ):
        sweep.save(ledger)
    if config.immich.mode == "jsonl_queue" and config.immich.remote_sync_dir:
        uuids = {str(record.get("uuid", "")).strip().upper() for record in asset_records} - {""}
        warnings += push_queue_companions(config, ledger, queue_uuids=len(uuids))
    return BridgeRunResult(
        status="ok",
        ops_planned=len(ops),
        ops_applied=applied,
        ops_missing=missing,
        albums_removed=removed,
        tombstones_added=tombstones_added,
        snapshot_refreshed=refreshed,
        warnings=warnings,
        immich_requests=stats.requests,
        immich_retries=stats.retries,
        immich_request_seconds=round(stats.seconds, 3),
        sweep=sweep.kind if sweep else None,
    )


def _record_first_seen(
    config: AppConfig, records: list[dict[str, object]], *, now_ts: float | None
) -> None:
    """Record when new photos were first seen in Immich, without ever failing the bridge."""
    now = time.time() if now_ts is None else now_ts
    with contextlib.suppress(OSError, sqlite3.Error):
        store = SyncStateStore(config.state_dir)
        store.mark_photos_seen((str(record["uuid"]) for record in records), seen_at=now)
        store.delete_old_sent_photos(now_ts=now)


def _scan_matched_nothing(config: AppConfig, records: list[dict[str, object]]) -> bool:
    """True when an Immich scan matched no exported asset although `export.db` has some."""
    export_db = config.state_dir / "export.db"
    if records or config.immich.mode != "immich_api" or not export_db.exists():
        return False
    return not ExportDbPathIndex.from_export_db(export_db, config.spool.dir).is_empty


def _bridge_warnings(
    config: AppConfig,
    unverified_albums: frozenset[str],
    *,
    matched_nothing: bool = False,
    malformed_records: int = 0,
) -> tuple[str, ...]:
    warnings: list[str] = []
    if config.immich.expect_readonly_mount:
        warnings.append(_mount_warning(config))
    if unverified_albums:
        names = ", ".join(terminal_safe_text(name) for name in sorted(unverified_albums))
        warnings.append(
            "Immich album membership unverified (could not be confirmed); "
            f"skipped album removals for: {names}"
        )
    if matched_nothing:
        warnings.append(_MATCHED_NOTHING_WARNING)
    if malformed_records:
        warnings.append(
            f"Skipped {malformed_records} metadata queue record(s) whose album or keyword fields "
            "are not lists of strings; no album removals were planned for their photos."
        )
    return tuple(warnings)


def _mount_warning(config: AppConfig) -> str:
    """Cite changed sidecars from the last saved NAS probe, else the standing reminder."""
    saved = load_saved_probe(config.state_dir)
    drift = saved.result.drift if saved is not None else None
    if saved is None or drift is None or not drift.sidecars.changed:
        return "Ensure Immich external library is mounted :ro to prevent XMP sidecar ping-pong."
    hours = saved.age_seconds(time.time()) / 3600
    return (
        f"The last NAS probe ({hours:.1f}h ago) found {drift.sidecars.changed} of "
        f"{drift.sidecars.checked} sampled XMP sidecars changed on the NAS (likely cause: Immich "
        "external library mounted read-write). Mount it :ro to stop XMP sidecar ping-pong."
    )


BridgeRecords = tuple[list[dict[str, object]], frozenset[str]]


def _fetch_bridge_records(
    config: AppConfig,
    *,
    record_canary: bool = False,
    stats: ImmichRequestStats | None = None,
    sweep: Sweep | None = None,
    dry_run: bool = False,
    warnings: list[str] | None = None,
) -> BridgeRecords:
    """Return bridge records plus album names whose Immich membership could not be verified.

    With `record_canary`, one extra offline-asset request and the counts from this run are
    written to `state_dir` as the Immich mount canary; an incremental tick keeps the live and
    matched counts of the last full sweep.
    An incremental `sweep` limits the records to assets updated since its watermark and assets
    newly added to an album, and becomes a full one if the server version is unknown. Its album
    cache is marked complete at the end. Without `sweep`, everything is read.
    Immich traffic is added to `stats` when given; it stays untouched if no request is sent.
    In `jsonl_queue` mode, problems with the queue on the NAS are added to `warnings` when given,
    and a `dry_run` leaves the local queue file alone.
    """
    if config.immich.mode == "jsonl_queue":
        queue_records, queue_warnings = fetch_jsonl_queue_records(config, dry_run=dry_run)
        if warnings is not None:
            warnings.extend(queue_warnings)
        return queue_records, frozenset()
    api_key = resolve_config_api_key(config)
    if not api_key:
        raise CloudAlbumSyncError("Immich API key not configured.")
    export_db = config.state_dir / "export.db"
    if not export_db.exists():
        return [], frozenset()
    index = ExportDbPathIndex.from_export_db(export_db, config.spool.dir)
    with ImmichClient(
        config.immich.url, api_key, timeout_seconds=config.immich.request_timeout_seconds
    ) as client:
        if stats is not None:
            client.stats = stats
        if sweep is None:
            sweep = Sweep.full(time.time(), "")
        if not sweep.is_full and client.server_version is None:
            sweep.make_full()
        mirror = config.forward_mirror
        membership, unverified = _album_membership(
            client,
            sweep.cache,
            page_size=config.immich.page_size,
            skip_prefix=None if mirror is None else mirror.album_prefix,
        )
        records: list[dict[str, object]] = []
        live_count = 0
        added = dict(sweep.cache.added or {})
        for asset in iter_external_assets(client, config.immich, updated_since=sweep.updated_since):
            sweep.observe(asset)
            added.pop(str(asset.get("id", "")), None)
            live_count += _is_under_root(asset, config)
            record = _bridge_record(asset, index, config, membership)
            if record is not None:
                records.append(record)
        for asset in added.values():
            record = _bridge_record(asset, index, config, membership)
            if record is not None:
                # A newer file of the same photo may be missing from this tick, so this one must
                # not decide the favorite.
                records.append(record | {"favorite": None})
        if record_canary:
            _record_bridge_canary(
                client,
                config,
                live_count=live_count,
                matched_count=len(records),
                full_sweep=sweep.is_full,
            )
    sweep.cache.complete = True
    return records, unverified


def _bridge_record(
    asset: dict[str, Any],
    index: ExportDbPathIndex,
    config: AppConfig,
    membership: dict[str, set[str]],
) -> dict[str, object] | None:
    """Return the reconciler record of an Immich asset, or None if it was not exported from here."""
    path = str(asset.get("originalPath", ""))
    uid = index.resolve(path, config.immich.external_root)
    if not uid:
        return None
    asset_id = str(asset.get("id", ""))
    return {
        "uuid": uid,
        "asset_id": asset_id,
        "originalPath": path,
        "updatedAt": str(asset.get("updatedAt", "")),
        # Albumless assets carry an explicit empty album set so removals reconcile.
        "albums": sorted(membership.get(asset_id, set())),
        "keywords": _asset_keywords(asset),
        "favorite": asset.get("isFavorite"),
        "isEdited": bool(asset.get("isEdited", False)),
        "visibility": asset.get("visibility"),
        "ownerId": asset.get("ownerId"),
    }


def _record_bridge_canary(
    client: ImmichClient,
    config: AppConfig,
    *,
    live_count: int,
    matched_count: int,
    full_sweep: bool,
) -> None:
    """Record the Immich mount canary without ever failing metadata reconciliation."""
    try:
        synced_count = SyncStateStore(config.state_dir, read_only=True).synced_count()
    except (OSError, sqlite3.Error, CloudAlbumSyncError):
        synced_count = 0
    with contextlib.suppress(OSError, CloudAlbumSyncError):
        record_immich_canary(
            config.state_dir,
            offline=_count_offline(client, config),
            live_count=live_count,
            matched_count=matched_count,
            synced_count=synced_count,
            full_sweep=full_sweep,
        )


def _is_under_root(asset: dict[str, Any], config: AppConfig) -> bool:
    path = str(asset.get("originalPath", ""))
    return strip_external_root(path, config.immich.external_root) is not None


def _count_offline(client: ImmichClient, config: AppConfig) -> tuple[int, bool] | None:
    """Return (offline assets under the root, page was full), or None if the request failed."""
    try:
        items = client.search_offline_assets(external_root=config.immich.external_root)
    except ImmichApiError:
        return None  # recorded as `unknown`; the canary must never fail the bridge tick
    return sum(_is_under_root(item, config) for item in items), len(items) >= OFFLINE_PAGE_SIZE


def _album_membership(
    client: ImmichClient,
    cache: AlbumCache | None = None,
    *,
    page_size: int = 100,
    skip_prefix: str | None = None,
) -> tuple[dict[str, set[str]], frozenset[str]]:
    """Map asset id -> album names, plus album names whose membership is unverified.

    Immich 2.x embeds `assets` in `GET /api/albums/{id}` (an explicit `[]` is a real answer).
    Immich 3.x+ omits the key; membership then comes from search `albumIds`, and once one album
    lacks `assets` the per-album GET is skipped for the rest of the run. Membership is marked
    unverified if: assetCount is missing/invalid or if search returns fewer/no assets than expected.

    Albums that `cache` knows with unchanged change fields are not requested. Verified albums are
    stored in `cache.current`; unverified ones never are. Members that the cache did not know are
    passed to `cache.note_added`.

    Albums under `skip_prefix` belong to the forward mirror (ADR-0007) and are ignored entirely.
    """
    cache = AlbumCache() if cache is None else cache
    membership: dict[str, set[str]] = {}
    unverified: set[str] = set()
    use_search = False
    for album in client.list_albums():
        album_id = str(album.get("id", ""))
        album_name = str(album.get("albumName", ""))
        if not album_id or not album_name:
            continue
        if skip_prefix is not None and has_album_prefix(album_name, skip_prefix):
            continue
        stamp = album_stamp(album)
        entry = cache.lookup(album_id, stamp)
        if entry is not None:
            asset_ids = entry.asset_ids
        else:
            assets, verified, use_search = fetch_album_assets(
                client, album, use_search=use_search, page_size=page_size
            )
            cache.note_added(album_id, assets)
            asset_ids = tuple(sorted({str(asset.get("id", "")) for asset in assets}))
            if not verified:
                unverified.add(album_name)
            elif stamp is not None:
                entry = CachedAlbum(stamp, asset_ids)
        if entry is not None:
            cache.current[album_id] = entry
        for asset_id in asset_ids:
            membership.setdefault(asset_id, set()).add(album_name)
    return membership, frozenset(unverified)


def _asset_keywords(asset: dict[str, Any]) -> list[str]:
    keywords: set[str] = set()
    for tag in asset.get("tags") or []:
        value = tag.get("value") or tag.get("name") if isinstance(tag, dict) else tag
        if isinstance(value, str) and value:
            keywords.add(value)
    return sorted(keywords)


def _check_plan_stacks_flags(args: argparse.Namespace) -> None:
    if args.plan_stacks and args.forward_albums:
        raise ConfigError("--plan-stacks cannot be combined with --forward-albums")
    if args.plan_stacks and (args.dry_run or args.full_reconcile):
        raise ConfigError("--plan-stacks cannot be combined with --dry-run or --full-reconcile")
    if args.sandbox and not args.plan_stacks:
        raise ConfigError("cas bridge --sandbox needs --plan-stacks")


def _check_plan_people_flags(args: argparse.Namespace) -> None:
    others = ("dry_run", "full_reconcile", "plan_stacks", "sandbox", "forward_albums")
    if args.plan_people and any(getattr(args, name) for name in others):
        flags = ", ".join(f"--{name.replace('_', '-')}" for name in others)
        raise ConfigError(f"--plan-people cannot be combined with any of {flags}")


def _stack_report(
    records: Collection[dict[str, Any]],
    unstacked_ids: Collection[str],
    *,
    requests: int = 0,
    warnings: tuple[str, ...] = (),
    sandbox: bool = False,
) -> dict[str, Any]:
    """Run the stack planner and return counts only: no names, paths, UUIDs or asset IDs."""
    plan = plan_stacks(records, unstacked_ids)
    kinds = Counter(group.kind for group in plan.groups)
    return {
        "matched_assets": len({rec["asset_id"] for rec in records}),
        "distinct_photos": len({rec["uuid"] for rec in records}),
        "multi_asset_photos": plan.multi_asset_photos,
        "stacks_to_create": {kind: kinds[kind] for kind in get_args(StackKind)},
        "extra_timeline_items": plan.removable_items,
        "skipped_photos": {
            "already_stacked": plan.already_stacked,
            "mixed_owner": plan.mixed_owner,
            "mixed_favorite": plan.mixed_favorite,
        },
        "immich_requests": requests,
        "sandbox": sandbox,
        "warnings": list(warnings),
    }


def _plan_library_stacks(config: AppConfig) -> dict[str, Any]:
    """Count duplicate timeline items in the external library without changing anything.

    Takes no lock and never opens the Photos library, so it also works with write-back off.
    """
    if config.immich.mode != "immich_api":
        raise ConfigError(
            f"--plan-stacks needs immich.mode immich_api, but it is {config.immich.mode}"
        )
    export_db = config.state_dir / "export.db"
    if not export_db.exists():
        raise CloudAlbumSyncError(f"export.db not found at {export_db}; run 'cas sync' first.")
    api_key = resolve_config_api_key(config)
    if not api_key:
        raise CloudAlbumSyncError("Immich API key not configured.")
    index = ExportDbPathIndex.from_export_db_copy(export_db, config.spool.dir)
    with ImmichClient(
        config.immich.url, api_key, timeout_seconds=config.immich.request_timeout_seconds
    ) as client:
        if not client.supports_unstacked_filter:
            # Checked before the full scan: such a server would report stacked photos as new.
            raise ImmichApiError(
                "--plan-stacks needs an Immich server that can filter out stacked assets; "
                "this one cannot, or its version is unknown."
            )
        found = (
            _bridge_record(asset, index, config, {})
            for asset in iter_external_assets(client, config.immich)
        )
        records = [rec for rec in found if rec is not None]
        # Read last: an asset that is missing here counts as already stacked, the safe side.
        unstacked_ids = {
            str(asset.get("id", ""))
            for asset in iter_external_assets(client, config.immich, unstacked_only=True)
        }
        requests = client.stats.requests
    matched_nothing = not records and not index.is_empty
    return _stack_report(
        records,
        unstacked_ids,
        requests=requests,
        warnings=(_MATCHED_NOTHING_WARNING,) if matched_nothing else (),
    )


def _plan_people(config: AppConfig) -> dict[str, Any]:
    """Count the named people in the archive and in Immich without changing anything.

    Like `_plan_library_stacks` it takes no lock. Errors leave out paths, and everything that can
    be checked on this Mac is checked before the first request.
    """
    if config.immich.mode != "immich_api":
        raise ConfigError(
            f"--plan-people needs immich.mode immich_api, but it is {config.immich.mode}"
        )
    advice = "Run `cas sync` (with the same --profile or --config), then try again."
    export_db = config.state_dir / "export.db"
    if not export_db.exists():
        raise CloudAlbumSyncError(f"There is no export.db in state_dir. {advice}")
    # Read the time before the content: a replacement in between can only overstate the age.
    saved_at = snapshot_watermark(config.state_dir)
    snapshot = load_saved_snapshot(config.state_dir)
    if not snapshot:
        raise CloudAlbumSyncError(
            f"The saved Photos snapshot is missing, empty or damaged. {advice}"
        )
    persons = {uuid: item.persons for uuid, item in snapshot.items()}
    if all(names is None for names in persons.values()):
        raise CloudAlbumSyncError(f"The saved Photos snapshot has no person names. {advice}")
    try:
        archived = ExportDbPathIndex.from_export_db_copy(export_db, config.spool.dir).uuids
    except ImmichApiError as exc:  # its message holds the path
        raise CloudAlbumSyncError(
            "export.db in state_dir cannot be read. If an export is running, try again after it."
        ) from exc
    api_key = resolve_config_api_key(config)
    if not api_key:
        raise CloudAlbumSyncError("Immich API key not configured.")
    with ImmichClient(
        config.immich.url, api_key, timeout_seconds=config.immich.request_timeout_seconds
    ) as client:
        immich_names = [person.name for person in client.list_people()]
        requests = client.stats.requests
    return {
        **asdict(count_people(persons, archived, immich_names)),
        "snapshot_age_seconds": max(0, int(time.time() - saved_at)),
        "immich_requests": requests,
    }


def _load_config_for(args: argparse.Namespace) -> AppConfig:
    """Load the config; for `--plan-people` a failure names no path."""
    if not getattr(args, "plan_people", False):
        return load_config(args.config)
    try:
        return load_config(args.config)
    except CloudAlbumSyncError as exc:  # its message can hold the resolved config path
        raise ConfigError(
            "The configuration could not be loaded. Run `cas doctor` for details."
        ) from exc


def _handle_status(args: argparse.Namespace) -> None:
    cfg = None if args.sandbox else load_config(args.config)
    nas_probe = None
    if cfg is not None and args.probe_remote:
        nas_probe = probe_remote(cfg, _local_library_uuid(cfg))
        problem = save_probe(cfg.state_dir, nas_probe)
        if problem:
            print(f"Note: {problem}", file=sys.stderr)
    report = evaluate_health(cfg, sandbox=args.sandbox, nas_probe=nas_probe)
    if args.swiftbar:
        # The actions control the default config, so a menu for another config has none.
        has_actions = not report.sandbox and args.config is None
        prefix = cas_command_prefix() if has_actions else None
        if prefix is not None and len(prefix) > 1:
            # Interpreter fallback: it may name a base Python without this package (venv
            # symlink), and SwiftBar actions run silently, so offer no actions at all.
            prefix = None
        sys.stdout.write(render_swiftbar(report, action_prefix=prefix))
        return
    if args.html is not None:
        html_text = render_dashboard_html(report)
        target = args.html.expanduser().resolve()
        with PinnedDir(target.parent, create=True) as pinned:
            pinned.write_atomic(target.name, html_text, mode=0o644)
        print(f"Wrote dashboard HTML to {target}")
        return
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
        return
    print(f"Overall: {report.overall.upper()}")
    _print_layers(report)


def _handle_status_all(args: argparse.Namespace) -> None:
    """Show every configuration; one that cannot be read is an error row, not a failure."""
    single = (args.config, args.html, args.sandbox or None, args.probe_remote or None)
    if any(option is not None for option in single):
        raise ConfigError(
            "--all cannot be combined with --profile, --config, --html, --sandbox or --probe-remote"
        )
    entries = existing_profiles()
    only_default = all(entry.name is None for entry in entries)
    if not entries or (args.swiftbar and only_default):
        # Same error without any config, and the same menu as before with only the default one.
        _handle_status(args)
        return
    profiles = evaluate_profiles(entries)
    overall = combined_overall(profiles)
    if args.swiftbar:
        sys.stdout.write(render_swiftbar_profiles(profiles))
        return
    if args.json:
        payload = {"overall": overall, "profiles": {p.name: p.to_dict() for p in profiles}}
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    print(f"Overall: {overall.upper()}")
    for profile in profiles:
        print(f"{profile.name}: {profile.overall.upper()}")
        if profile.report is None:
            print(f"  [ERROR] {profile.error}")
        else:
            _print_layers(profile.report)


def _print_layers(report: HealthReport) -> None:
    for layer in report.layers:
        print(f"  [{layer.status.upper()}] {layer.layer}: {layer.summary}")


def _handle_dashboard(args: argparse.Namespace) -> None:
    path = write_dashboard(load_config(args.config))
    verb = "Opened" if open_dashboard(path) else "Wrote"
    print(f"{verb} dashboard {path}")


def _local_library_uuid(cfg: AppConfig) -> str | None:
    """Photos library UUID for the marker identity check, or None when it cannot be read."""
    try:
        meta = verify_photos_library_schema(cfg.photos.library_path)
    except CloudAlbumSyncError:
        return None
    return str(meta.get("library_uuid") or "") or None


def _handle_doctor(args: argparse.Namespace) -> None:
    """Print the doctor report, then save the first identity baseline if every check passed.

    An existing baseline is never replaced. Terminal's own grants can let doctor pass while the
    LaunchAgent's interpreter has lost access, so only `cas launchd install` clears a drift.
    """
    cfg = load_config(args.config)
    identity = check_identity(cfg.state_dir)
    report = run_doctor(
        cfg,
        redact=args.redact,
        probe_remote=args.probe_remote,
        probe_immich=args.probe_immich,
        identity=identity,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    if identity.current is None or _has_error_check(report.get("checks", {})):
        return
    if load_baseline(cfg.state_dir).status is not BaselineStatus.MISSING:
        return
    problem = record_baseline(cfg.state_dir, identity.current)
    if problem:
        print(f"Note: {problem}", file=sys.stderr)


def _handle_restore(args: argparse.Namespace) -> int:
    """Print the restore check; return 1 if a checked field has a gap (never for the sandbox)."""
    report = sandbox_restore_report() if args.sandbox else verify_archive(load_config(args.config))
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        sys.stdout.write(render_report(report))
    return 0 if report.sandbox or report.complete else 1


# `exposed` (hidden or deleted photos visible in Immich) and `no_manifest` (nothing transferred yet)
# say nothing about macOS permissions. Neither do `newer` and `older` (Immich version not tested).
# `not_in_immich` is an advisory state about deleted photo visibility, not an error.
_BENIGN_CHECK_STATES = frozenset(
    {
        "ok",
        "not_available",
        "not_applicable",
        "newer",
        "older",
        EXPOSED,
        NO_MANIFEST,
        "not_in_immich",
    }
)


def _check_failed(value: Any) -> bool:
    """True for `ERROR...` strings and structured checks with an error or non-ok status/state."""
    if isinstance(value, str):
        return value.startswith("ERROR")
    if isinstance(value, dict):
        if value.get("error"):
            return True
        return any(
            key in value and value[key] not in _BENIGN_CHECK_STATES for key in ("status", "state")
        )
    return False


def _has_error_check(checks: dict[str, Any]) -> bool:
    """True when a current check failed; the saved NAS probe is history and never counts."""
    return any(_check_failed(v) for name, v in checks.items() if name != LAST_PROBE_CHECK)


def _select_profile(args: argparse.Namespace) -> str | None:
    """Point `args.config` at the `--profile` file; return the profile the config belongs to."""
    if args.profile is not None:
        args.config = profile_config_path(args.profile)
    return None if args.config is None else profile_from_config_path(args.config)


def _handle_init(args: argparse.Namespace, profile: str | None) -> None:
    if args.output is not None and args.profile is not None:
        raise ConfigError("--output cannot be combined with --profile")
    # `init` ignores --config, except for a file in the profiles folder.
    output = args.output or (args.config if profile is not None else DEFAULT_CONFIG_PATH)
    output = output.expanduser()
    profile = profile_from_config_path(output)
    if profile is None:
        target, text = output.resolve(), render_default_config()
    else:
        profiles_dir = output.parent.parent.resolve() / output.parent.name
        target, text = profiles_dir / output.name, render_profile_config(profile)
    with PinnedDir(target.parent, create=True, mode=0o700) as pinned:
        pinned.write_atomic(target.name, text, mode=0o600)
    print(f"Initialized starter config at {target} (mode 0600)")


def _refuse_for_profile(command: str, profile: str | None) -> None:
    """Stop commands that do not act on one profile.

    `cas setup` writes files of the default configuration; the menu bar app shows all profiles.
    """
    if profile is None or command not in ("setup", "menubar"):
        return
    if command == "menubar":
        raise ConfigError(
            "'cas menubar' is not supported for named profiles: one app shows every profile. "
            "Run it without --profile."
        )
    raise ConfigError(
        f"'cas setup' is not supported for named profiles. Run "
        f"'{profile_init_command(profile)}' and edit the file it writes."
    )


def _require_isolated_profile(cfg: AppConfig) -> None:
    """Stop when another profile shares a folder, Photos library or NAS path with this one."""
    report = check_isolation(cfg, load_config)
    for label in report.unchecked:
        print(
            f"WARN: {label} could not be loaded, so it was not checked for shared folders, "
            "Photos libraries or NAS paths.",
            file=sys.stderr,
        )
    if report.conflicts:
        found = "; ".join(conflict.message for conflict in report.conflicts)
        raise ConfigError(
            f"Profiles overlap: {found}. Nothing was started. "
            "Give each profile its own folders, Photos library and NAS path."
        )


def _launchd_status_all() -> dict[str, bool]:
    """Status of the default config, all named profiles, and agents whose config is gone."""
    names = {entry.name for entry in list_profiles()} | installed_agent_profiles()
    return {label: found for name in names for label, found in launchd_status(profile=name).items()}


def _handle_launchd(args: argparse.Namespace, profile: str | None) -> None:
    """Manage the LaunchAgents of `profile`, or of the default config when it is None.

    `uninstall` and `status` never load the config, so they also work when it is broken or gone.
    """
    if args.launchd_cmd in ("uninstall", "status"):
        if args.all_profiles and args.config is not None:
            raise ConfigError("--all cannot be combined with --profile or --config")
        if args.launchd_cmd == "status":
            status = _launchd_status_all() if args.all_profiles else launchd_status(profile=profile)
            print(json.dumps(status, indent=2, sort_keys=True))
            return
        removed = (
            uninstall_all_launchd_agents()
            if args.all_profiles
            else uninstall_launchd_agents(profile=profile)
        )
        for name in removed:
            print(f"Removed {name}")
        return
    cfg = load_config(args.config)
    if args.launchd_cmd == "render":
        plists = render_launchd_plists(cfg.state_dir, config_path=cfg.config_path, profile=profile)
        for name, data in plists.items():
            print(f"# --- {name} ---")
            print(data.decode("utf-8"))
        return
    _require_isolated_profile(cfg)
    written, messages = install_and_record_identity(
        cfg.state_dir, config_path=cfg.config_path, profile=profile
    )
    for path in written:
        print(f"Installed {path}")
    for message in messages:
        print(message)


def _handle_menubar(args: argparse.Namespace) -> None:
    """Manage the menu bar app; the configuration is never loaded."""
    if args.menubar_cmd == "status":
        status = menubar_status(args.app_dir)
        if args.json:
            print(json.dumps(status, indent=2, sort_keys=True))
        else:
            sys.stdout.write(render_menubar_status(status))
        return
    messages = (
        install_menubar_app(args.app_dir, login_agent=not args.no_login_agent)
        if args.menubar_cmd == "install"
        else uninstall_menubar_app(args.app_dir)
    )
    for message in messages:
        print(message)


def _run_flush(args: argparse.Namespace, profile: str | None) -> int:
    """Start the flush LaunchAgent, or run `cas flush` here when launchd cannot start it."""
    if start_flush_agent(None if args.config is None else Path(args.config), profile):
        print("Started the flush LaunchAgent; it continues in the background.")
        return 0
    selector = [] if args.config is None else [f"--config={args.config}"]
    return main([*selector, "flush"])


def _handle_problems(args: argparse.Namespace) -> None:
    cfg = load_config(args.config)
    store = SyncStateStore(cfg.state_dir)
    if args.problems_cmd == "list":
        print(
            json.dumps([p.to_dict() for p in store.list_problem_assets()], indent=2, sort_keys=True)
        )
        return
    cleared = store.clear_problem_assets(asset_uuid=args.uuid, clear_all=args.clear_all)
    store.write_skip_and_problem_files(current_signatures=load_current_signatures(cfg.state_dir))
    print(f"Cleared {cleared} problem asset record(s).")


def _handle_pause(args: argparse.Namespace) -> None:
    cfg = load_config(args.config)
    hours = None if args.indefinite else args.hours
    pause = save_pause(cfg.state_dir, now_ts=time.time(), hours=hours, reason=args.reason)
    end = "resumed" if pause.paused_until is None else pause.to_dict()["paused_until"]
    note = f" (reason: {pause.reason})" if pause.reason else ""
    print(f"Paused until {end}{note}")


def _handle_resume(args: argparse.Namespace) -> None:
    clear_pause(load_config(args.config).state_dir)
    print("Resumed: no pause is active.")


class _GateCheck:
    """Evaluates the run gate and keeps the last answer, which also decides what follows a stop."""

    def __init__(self, cfg: AppConfig) -> None:
        self._cfg = cfg
        self.last = RunGate(mode="full")
        self._first = True

    def __call__(self) -> RunGate:
        # Only the check at the start may compile: later ones run while an export is watched.
        compile_helper, self._first = self._first, False
        self.last = evaluate_run_gate(
            self._cfg.state_dir,
            now_ts=time.time(),
            power=self._cfg.power,
            network=self._cfg.network,
            compile_helper=compile_helper,
        )
        return self.last


def _gate_applies(args: argparse.Namespace) -> bool:
    return args.command in _PAUSABLE_COMMANDS and not (args.dry_run or args.ignore_pause)


def _heartbeat_url(cfg: AppConfig, command: HeartbeatCommand) -> str | None:
    """Return the ping URL of `command`, or None when no ping can be sent for it."""
    if cfg.monitoring.provider == "disabled":
        return None
    try:
        return resolve_heartbeat_url(cfg, command)
    except Exception:  # monitoring must never stop a run
        print("WARN: heartbeat URL could not be read, so no ping is sent", file=sys.stderr)
        return None


class _RunHeartbeats:
    """Records how a run ends and pings the monitor; without `prepare` or a URL it sends nothing.

    A problem only prints a fixed warning, so pings never change the result of a run.
    """

    def __init__(self, cfg: AppConfig, command: Any) -> None:
        self._cfg = cfg
        self._command = command
        self._url: str | None = None
        self._started = False
        self._file_warned = False
        self._end: Heartbeat | None = None  # set when the run ended early without an exception

    def prepare(self) -> None:
        """Read the ping URL and deliver what the last run of the other command could not send.

        The own saved result goes first: a flush could otherwise deliver it during this run, and
        the monitor would take it for the end of this run.
        """
        with self._file_problems(self._command):
            discard_unsent(self._cfg.state_dir, self._command, now_ts=time.time())
        self._url = _heartbeat_url(self._cfg, self._command)
        for command in _HEARTBEAT_COMMANDS:
            if command != self._command:
                self._resend(command)

    def _resend(self, command: HeartbeatCommand) -> None:
        now_ts, state_dir = time.time(), self._cfg.state_dir
        saved = load_record(state_dir, command, now_ts=now_ts)
        if saved is None or saved.heartbeat is None:
            return
        if saved.is_expired(now_ts):
            with self._file_problems(command):
                clear_record(state_dir, command)
            return
        url = _heartbeat_url(self._cfg, command)
        if url is None:
            return
        result = self._ping(url, saved.heartbeat)
        if result.outcome == "unsent":
            return  # the file keeps the original time
        # A run of `command` may have begun or ended meanwhile, and then the file is its own.
        now_ts = time.time()
        if load_record(state_dir, command, now_ts=now_ts) == saved:
            self._save(command, HeartbeatRecord.create(result, saved.heartbeat, now_ts=now_ts))

    def _save(self, command: HeartbeatCommand, record: HeartbeatRecord) -> None:
        with self._file_problems(command):
            save_record(self._cfg.state_dir, command, record)

    @contextlib.contextmanager
    def _file_problems(self, command: HeartbeatCommand) -> Iterator[None]:
        """Turn a failed change of a record into one warning per run."""
        try:
            yield
        except (OSError, UnsafePathError):
            if not self._file_warned:
                print(f"WARN: heartbeat: cannot update {record_file(command)}", file=sys.stderr)
            self._file_warned = True

    def start(self) -> None:
        """Ping `start`: the run has its locks and is about to begin its first phase."""
        self._started = True
        if self._url is not None:
            self._ping(self._url, Heartbeat("start", self._command))

    def hold(self, status: str) -> None:
        self._end = self._final("held", reason=status)

    def exhaust(self) -> None:
        self._end = self._failure(EXPORT_ATTEMPTS_EXHAUSTED)

    def finish(self) -> None:
        """Ping the result of a run that raised nothing; call it once the run lock is free."""
        if self._url is not None:
            self._send_final(self._end or self._health())

    def fail(self, exc: Exception) -> None:
        """Ping `fail`, or `held` for a flush that found the run lock taken."""
        failure = failure_for(exc)
        if isinstance(exc, LockHeldError) and self._command == "flush" and not self._started:
            self._send_final(self._final("held", reason=failure.reason))
        else:
            self._send_final(self._failure(failure))

    def _failure(self, failure: Failure) -> Heartbeat:
        return replace(self._final("fail", reason=failure.reason), layer=failure.layer)

    def _health(self) -> Heartbeat:
        """Build `ok` or `warn` from the layer names and statuses, never from the summaries."""
        try:
            layers = evaluate_health(self._cfg).layers
        except Exception:  # the run itself finished, so this must not fail it
            return self._final("warn", reason=HEALTH_UNAVAILABLE)
        warn = tuple(layer.layer for layer in layers if layer.status != "ok")
        return replace(self._final("warn" if warn else "ok"), warn_layers=warn)

    def _final(self, status: HeartbeatStatus, *, reason: str | None = None) -> Heartbeat:
        now = datetime.fromtimestamp(time.time(), UTC)
        return Heartbeat(status, self._command, reason=reason, finished_at=now)

    def _send_final(self, heartbeat: Heartbeat) -> None:
        if self._url is None:
            return
        result = self._ping(self._url, heartbeat)
        self._save(self._command, HeartbeatRecord.create(result, heartbeat, now_ts=time.time()))

    def _ping(self, url: str, heartbeat: Heartbeat) -> PingResult:
        result = send_heartbeat(url, heartbeat, provider=self._cfg.monitoring.provider)
        if result.outcome not in ("sent", "skipped"):
            print(
                f"WARN: heartbeat '{heartbeat.status}' was not sent: {result.detail}",
                file=sys.stderr,
            )
        return result


def _update_export_hold(cfg: AppConfig, status: str) -> None:
    """Save or clear the hold record after an export result; a failure only prints a warning."""
    try:
        if status in AUTOMATIC_HOLD_STATUSES:
            save_export_hold(cfg.state_dir, now_ts=time.time(), status=status)
        elif status in _HOLD_CLEARING_STATUSES:
            clear_export_hold(cfg.state_dir)
    except (OSError, UnsafePathError) as exc:
        print(f"WARNING: cannot update {EXPORT_HOLD_FILE}: {exc}", file=sys.stderr)


def _report_held_run(cfg: AppConfig, command: str, gate: RunGate) -> None:
    """Record a held export, then report the run in the JSON shape of its first phase."""
    if command == "flush":
        transfer = TransferRunResult(status=gate.status, detail=gate.detail)
        payload = {"transfer": transfer.to_dict()}
    else:
        _update_export_hold(cfg, gate.status)
        payload = {"spool": SpoolRunResult(status=gate.status, detail=gate.detail).to_dict()}
    print(json.dumps(payload, indent=2, sort_keys=True))


@contextlib.contextmanager
def _shared_turn(
    command: str, dry_run: bool, cfg: AppConfig, lock: RunLock
) -> Iterator[tuple[bool, bool]]:
    """Hold the lock shared by all configs of this macOS user.

    Yields `(may_work, waited)`. `flush` skips while another run holds it; other commands wait.
    A dry run never takes the lock.
    """
    if dry_run:
        yield True, False
        return
    slot = RunSlot(profile=config_label(cfg.profile, cfg.config_path), command=command)
    if not slot.acquire(wait=command != "flush"):
        busy = RunGate(mode="pause", status=SKIPPED_BUSY, detail=f"running: {slot.holder}")
        _report_held_run(cfg, command, busy)
        yield False, False
        return
    try:
        lock.restart_clock()
        yield True, slot.waited
    finally:
        slot.release()


def _print_phase(name: str, result: Mapping[str, object]) -> None:
    print(json.dumps({name: result}, indent=2, sort_keys=True))


def _record_library_presence(
    cfg: AppConfig, store: SyncStateStore, library_uuid: str
) -> LibraryChanges | None:
    """Record which photos the new snapshot has and lacks, without ever failing the run."""
    try:
        with PinnedDir(cfg.state_dir) as state:
            manifest = read_local_manifest(state, library_uuid)
        return store.update_library_presence(
            library_uuid,
            load_shared_library_flags(cfg.state_dir),
            snapshot_ts=snapshot_watermark(cfg.state_dir),
            gone_before=[a.uuid for a in manifest.assets if not a.in_library] if manifest else (),
        )
    except Exception:  # the export matters more than this record
        # Fixed text: the error can contain private names or paths.
        print(
            "WARNING: could not record which photos left Apple Photos; "
            "the export continues and the next run tries again",
            file=sys.stderr,
        )
        return None


def _run_phases(
    cfg: AppConfig,
    command: str,
    *,
    dry_run: bool,
    emit: Callable[[str, dict[str, Any]], None],
    gate: _GateCheck | None = None,
    held: RunGate | None = None,
    full_reconcile: bool = False,
    heartbeats: _RunHeartbeats | None = None,
) -> bool:
    """Run the phases of `command` under the run lock, passing each phase result to `emit`.

    `held` is the run gate evaluated before the lock; `flush_only` makes a sync continue like
    `cas flush`. `heartbeats` is told when the work starts or is held. Returns False when the
    export used up its attempts, which skips later phases.
    """
    held = held if held is not None else RunGate(mode="full")
    heartbeats = heartbeats or _RunHeartbeats(cfg, command)
    store = SyncStateStore(cfg.state_dir)
    with (
        RunLock(cfg.state_dir, command=command) as lock,
        _shared_turn(command, dry_run, cfg, lock) as (may_work, waited),
    ):
        if not may_work:
            heartbeats.hold(SKIPPED_BUSY)
            return True
        if waited and gate is not None:
            # A pause or power change may have happened while this run waited for its turn.
            held = gate()
            if held.mode == "pause" or (held.mode == "flush_only" and command == "export"):
                _report_held_run(cfg, command, held)
                heartbeats.hold(held.status)
                return True
        heartbeats.start()
        if command == "sync" and held.mode == "flush_only":
            _report_held_run(cfg, command, held)  # then continue exactly like `cas flush`
        if command in ("sync", "export") and held.mode == "full":
            check_osxphotos_cli(xmp_person_names=cfg.spool.xmp_person_names)
            meta = verify_photos_library_schema(cfg.photos.library_path)
            changes = None
            if not dry_run:
                refresh_photos_snapshot(cfg, force=True)  # live signatures for skip list
                changes = _record_library_presence(cfg, store, str(meta["library_uuid"]))
            spool_res = run_spool_export(cfg, store, dry_run=dry_run, gate=gate)
            if changes is not None:
                spool_res = replace(
                    spool_res, photos_left=changes.left, photos_returned=changes.returned
                )
            emit("spool", spool_res.to_dict())
            if not dry_run:
                _update_export_hold(cfg, spool_res.status)
            lock.heartbeat()
            export_held = spool_res.status in HELD_STATUSES
            if export_held and (gate is None or gate.last.mode != "flush_only"):
                heartbeats.hold(spool_res.status)
                return True  # nothing more may run, and a hold never notifies
            if not (dry_run or export_held) and spool_res.quarantined_uuids:
                send_notification(
                    "CloudAlbumSync",
                    f"Quarantined {len(spool_res.quarantined_uuids)} stalling asset(s).",
                )
            if spool_res.status == "exhausted_attempts":
                return False
            if command == "export":
                return True
            lib_uuid = str(meta["library_uuid"])
        elif command == "bridge" and (
            cfg.immich.mode == "disabled" or not cfg.photos.writeback_enabled
        ):
            lib_uuid = ""
        else:
            meta = verify_photos_library_schema(cfg.photos.library_path)
            lib_uuid = str(meta["library_uuid"])

        if command in ("sync", "transfer", "flush"):
            tx_res = run_transfer(cfg, store, library_uuid=lib_uuid, dry_run=dry_run)
            emit("transfer", tx_res.to_dict())
            lock.heartbeat()
            if not dry_run:
                request_scan_after_transfer(cfg, tx_res)
            if command == "transfer":
                return True

        if command in _BRIDGE_COMMANDS:
            bridge = _run_bridge_phase(cfg, dry_run=dry_run, full_reconcile=full_reconcile)
            emit("bridge", bridge.to_dict())
    return True


def _check_forward_albums_args(args: argparse.Namespace) -> None:
    if not args.dry_run:
        raise ConfigError(
            "Writing Photos albums to Immich is not available yet. Add --dry-run to see what "
            "--forward-albums would do."
        )
    if args.full_reconcile:
        raise ConfigError("--forward-albums cannot be combined with --full-reconcile.")


def _handle_forward_albums(cfg: AppConfig) -> None:
    """Print the plan of the album mirror and save its counts.

    Takes no run lock and opens no state store, because both create files in `state_dir`.
    """
    if cfg.immich.mode != "immich_api":
        raise ConfigError(
            f"--forward-albums needs immich.mode 'immich_api', but it is {cfg.immich.mode!r}."
        )
    settings = forward_mirror_settings(cfg)
    now = time.time()
    inputs = load_mirror_inputs(cfg, settings.album_prefix, now_ts=now)
    api_key = resolve_config_api_key(cfg)
    if not api_key:
        raise CloudAlbumSyncError("Immich API key not configured.")
    with ImmichClient(
        cfg.immich.url, api_key, timeout_seconds=cfg.immich.request_timeout_seconds
    ) as client:
        result = plan_mirror(inputs, client, iter_external_assets(client, cfg.immich), now_ts=now)
    _print_phase("forward_mirror", result.to_dict())
    try:
        save_mirror_summary(cfg.state_dir, result)
    except (OSError, UnsafePathError) as exc:
        print(f"WARNING: cannot save {FORWARD_MIRROR_FILE}: {exc}", file=sys.stderr)


def _dry_run_phases(cfg: AppConfig) -> dict[str, dict[str, Any]]:
    """Run the equivalent of `cas sync --dry-run` and return each phase result by name."""
    phases: dict[str, dict[str, Any]] = {}
    _run_phases(cfg, "sync", dry_run=True, emit=phases.__setitem__)
    return phases


def _handle_setup(args: argparse.Namespace) -> int:
    checks = FinalChecks(doctor=lambda cfg: run_doctor(cfg, redact=True), dry_run=_dry_run_phases)
    return run_setup(args.config, answers_path=args.answers, checks=checks)


def _handle_migrate(args: argparse.Namespace) -> None:
    cfg = load_config(args.config)
    _require_isolated_profile(cfg)
    inputs = MigrateInputs(**{f.name: getattr(args, f.name) for f in fields(MigrateInputs)})
    _print_phase("migrate", run_migrate(cfg, inputs, dry_run=args.dry_run))


def _run_command(cfg: AppConfig, args: argparse.Namespace, heartbeats: _RunHeartbeats) -> int:
    """Check the profile and the run gate, then run the phases of `args.command`."""
    _require_isolated_profile(cfg)
    if getattr(args, "plan_stacks", False):
        _print_phase("stack_plan", _plan_library_stacks(cfg))
        return 0
    if getattr(args, "plan_people", False):
        _print_phase("people_plan", _plan_people(cfg))
        return 0
    if getattr(args, "forward_albums", False):
        _handle_forward_albums(cfg)
        return 0
    check_gate = _GateCheck(cfg) if _gate_applies(args) else None
    held = check_gate() if check_gate is not None else RunGate(mode="full")
    if held.mode == "pause" or (held.mode == "flush_only" and args.command == "export"):
        _report_held_run(cfg, args.command, held)
        heartbeats.hold(held.status)
        return 0
    if not _run_phases(
        cfg,
        args.command,
        dry_run=args.dry_run,
        emit=_print_phase,
        gate=check_gate,
        held=held,
        full_reconcile=getattr(args, "full_reconcile", False),
        heartbeats=heartbeats,
    ):
        heartbeats.exhaust()
        print("ERROR: export attempts exhausted", file=sys.stderr)
        return 1
    return 0


def _run_monitored(cfg: AppConfig, args: argparse.Namespace) -> int:
    """Run the command and ping its end; an interrupted run sends nothing more."""
    heartbeats = _RunHeartbeats(cfg, args.command)
    if args.command in _HEARTBEAT_COMMANDS and not args.dry_run:
        heartbeats.prepare()
    try:
        code = _run_command(cfg, args, heartbeats)
    except Exception as exc:
        heartbeats.fail(exc)
        raise
    heartbeats.finish()
    return code


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `cloudalbumsync` and `cas`."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        profile = _select_profile(args)
        _refuse_for_profile(args.command, profile)
        if args.command == "init":
            _handle_init(args, profile)
            return 0
        if args.command == "setup":
            return _handle_setup(args)
        if args.command == "migrate":
            _handle_migrate(args)
            return 0
        if args.command == "status":
            (_handle_status_all if args.all_profiles else _handle_status)(args)
            return 0
        if args.command == "dashboard":
            _handle_dashboard(args)
            return 0
        if args.command == "doctor":
            if args.schema_fingerprint:
                print(render_schema_fingerprint(args.config))
                return 0
            _handle_doctor(args)
            return 0
        if args.command == "restore":
            return _handle_restore(args)
        if args.command == "launchd":
            if args.launchd_cmd == "run-flush":
                return _run_flush(args, profile)
            _handle_launchd(args, profile)
            return 0
        if args.command == "menubar":
            _handle_menubar(args)
            return 0
        if args.command == "problems":
            _handle_problems(args)
            return 0
        # Neither command takes the run lock: a pause may be requested during a long export.
        if args.command == "pause":
            _handle_pause(args)
            return 0
        if args.command == "resume":
            _handle_resume(args)
            return 0
        if args.command == "bridge":
            _check_plan_people_flags(args)
            _check_plan_stacks_flags(args)
            if args.sandbox:
                report = _stack_report(SANDBOX_STACK_RECORDS, SANDBOX_UNSTACKED_IDS, sandbox=True)
                _print_phase("stack_plan", report)
                return 0

        if getattr(args, "forward_albums", False):
            _check_forward_albums_args(args)
        return _run_monitored(_load_config_for(args), args)
    except CloudAlbumSyncError as exc:
        msg = redact_sensitive_text(str(exc))
        # A dry run, a report and the sandbox have a reader in front of them.
        quiet_flags = ("dry_run", "plan_stacks", "plan_people", "sandbox")
        silent = any(getattr(args, name, False) for name in quiet_flags)
        if args.command in ("sync", "export", "transfer", "flush", "bridge") and not silent:
            send_notification("CloudAlbumSync", f"{args.command} failed: {msg[:160]}")
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
