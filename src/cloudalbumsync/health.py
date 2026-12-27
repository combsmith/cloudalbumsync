"""Four-layer health evaluation, redacted diagnostics, SwiftBar, and static HTML dashboard."""

from __future__ import annotations

import hashlib
import html
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from importlib.resources import files
from pathlib import Path
from typing import Any, Literal

import httpx

from . import remote_probe
from ._safe_io import PinnedDir, resolve_trusted_binary
from .archive_manifest import read_manifest
from .canary import check_osxphotos_cli, verify_photos_library_schema
from .config import load_config
from .credentials import (
    HEARTBEAT_URL_VARS,
    HeartbeatJob,
    resolve_config_api_key,
    resolve_heartbeat_url,
)
from .deleted_photos import HINTS as DELETED_HINTS
from .deleted_photos import NO_MANIFEST, DeletedExposure, evaluate_deleted
from .exceptions import (
    ArchiveManifestFormatError,
    ArchiveManifestVersionError,
    CanaryFailedError,
    CloudAlbumSyncError,
    ConfigError,
    ImmichApiError,
    PauseStateError,
    UnsafePathError,
)
from .heartbeat_state import load_record
from .hidden_photos import HINTS as EXPOSURE_HINTS
from .hidden_photos import HiddenExposure, evaluate_exposure
from .immich import (
    NO_LIVE_ASSETS,
    OFFLINE_SPIKE,
    PATH_MISMATCH,
    ExportDbPathIndex,
    ImmichCanary,
    ImmichClient,
    ImmichLibrary,
    iter_external_assets,
    load_immich_canary,
)
from .immich_contract import NEWEST_TESTED_VERSION, OLDEST_TESTED_VERSION
from .ledger import ProvenanceLedger
from .library_scan import (
    NoMatch,
    ScanRequest,
    failure_outcome,
    find_library,
    load_scan_request,
    usable_scan_key,
)
from .lock import inspect_lock
from .models import (
    AppConfig,
    HealthLayerStatus,
    HealthReport,
    PhotoVisibility,
    RemoteProbeResult,
    SidecarCheckResult,
)
from .network_cost import network_policy_check
from .pause import PAUSE_STATE_FILE, PauseState, load_pause
from .photos_jxa import load_mirror_snapshot, load_snapshot_uuids, snapshot_watermark
from .profiles import RESERVED_PROFILE_NAME, ProfileEntry, check_isolation, list_profiles
from .remediation import (
    canary_hints,
    delay_hints,
    heartbeat_hints,
    probe_hints,
    scan_hints,
    version_hints,
)
from .remote_probe import Runner
from .remote_sample import redact_drift
from .run_gate import ExportHold, load_export_hold
from .sandbox import sandbox_health_report
from .sanitizers import (
    redact_literal_tokens,
    redact_sensitive_text,
    swiftbar_safe_text,
    terminal_safe_text,
)
from .spool import dir_size_bytes
from .sync_db import SyncStateStore, measure_visibility
from .tcc_identity import (
    STATUS_TIMEOUT_SECONDS,
    IdentityComparison,
    check_identity,
    doctor_check,
)
from .transfer import LAST_BACKUP_STAMP

LAST_PROBE_CHECK = "last_nas_probe"
NEW_PHOTO_DELAY = "new_photo_delay"
LAST_SCAN_REQUEST = "last_scan_request"
_SCAN_PERMISSIONS = ("library.read", "library.update")
ScanKeyState = Literal[
    "ok",
    "not_applicable",
    "no_key",
    "rejected",
    "missing_permission",
    "not_admin",
    "unreachable",
    "error",
    NoMatch,
]
DASHBOARD_FILE = "dashboard.html"
# SwiftBar passes the program path to a login shell and quotes it only when it has a space.
_SHELL_SAFE_PATH_RE = re.compile(r"[A-Za-z0-9._/+@-]+")
_UNSAFE_PATH_NOTE = "Actions unavailable: unsupported characters in the path of the cas program"
_FLUSH_ACTION = ("Flush Now", ("launchd", "run-flush"))
_PAUSE_ACTION = ("Pause 4 Hours", ("pause", "--hours", "4"))
_RESUME_ACTION = ("Resume", ("resume",))
_DASHBOARD_ACTION = ("Open Dashboard", ("dashboard",))


def evaluate_health(
    config: AppConfig | None = None,
    *,
    sandbox: bool = False,
    now_ts: float | None = None,
    nas_probe: RemoteProbeResult | None = None,
    identity: IdentityComparison | None = None,
) -> HealthReport:
    """Evaluate all four CloudAlbumSync observability layers.

    `nas_probe` (from the opt-in `--probe-remote`) is attached to the transfer layer; any
    state other than `ok`, or a sampled file that is missing, resized, or (for sidecars) changed
    on the NAS, downgrades that layer to `warn`. Interpreter identity drift (`identity`, checked
    here when omitted) downgrades the freshness layer; it is never saved from here.
    """
    now = time.time() if now_ts is None else now_ts
    if sandbox or config is None:
        return sandbox_health_report(now)

    store = SyncStateStore(config.state_dir, read_only=True)
    ledger = ProvenanceLedger(
        config.state_dir,
        managed_album_prefixes=config.photos.managed_album_prefixes,
        managed_keyword_prefixes=config.photos.managed_keyword_prefixes,
        protected_albums=config.photos.protected_albums,
        folder_albums=config.photos.nested_album_folders,
        create=False,
    )
    lock_info = inspect_lock(config.state_dir)
    summary = store.summary()

    spool_gb = dir_size_bytes(config.spool.dir) / (1024**3)
    usage_target = (
        config.spool.dir
        if config.spool.dir.exists()
        else next((p for p in config.spool.dir.parents if p.exists()), Path("/"))
    )
    free_gb = shutil.disk_usage(usage_target).free / (1024**3)
    spool_status = (
        "warn"
        if (
            free_gb < config.spool.free_min_gb
            or spool_gb >= config.spool.max_gb
            or summary["quarantined_count"] > 0
        )
        else "ok"
    )

    spool_summary = (
        f"Spool {spool_gb:.1f}/{config.spool.max_gb:.1f} GiB, free {free_gb:.1f} GiB, "
        f"{summary['problem_count']} problem ({summary['quarantined_count']} quarantined)"
    )
    spool_details: dict[str, Any] = {
        "spool_gb": round(spool_gb, 2),
        "free_gb": round(free_gb, 2),
        **summary,
    }
    hold = load_export_hold(config.state_dir)
    if hold is not None:
        if hold.is_overdue(now):
            spool_status = "warn"
        # The notice comes first: SwiftBar and MCP cut long summaries.
        spool_summary = f"{_fmt_hold(hold)}; {spool_summary}"
        spool_details["export_hold"] = _hold_details(hold)

    backup_stamp = config.state_dir / LAST_BACKUP_STAMP
    backup_age_days: float | None = None
    if backup_stamp.exists():
        try:
            backup_age_days = (now - float(backup_stamp.read_text().strip())) / 86400
        except ValueError:
            backup_age_days = 36500.0  # unreadable stamp: report as stale, keep JSON finite
    transfer_status = (
        "ok"
        if (
            (backup_age_days is None and summary["synced_count"] == 0)
            or (
                backup_age_days is not None
                and backup_age_days < config.nas.db_backup_interval_days * 2
            )
        )
        else "warn"
    )
    transfer_summary = (
        f"{summary['synced_count']} synced UUIDs; DR backup age={_fmt_days(backup_age_days)}"
    )
    transfer_details: dict[str, Any] = {
        "synced_count": summary["synced_count"],
        "db_backup_age_days": backup_age_days,
    }
    checks: dict[str, Any] = {"lock": lock_info}
    if nas_probe is not None:
        if nas_probe.state != "ok" or (nas_probe.drift and nas_probe.drift.found_drift):
            transfer_status = "warn"
        transfer_summary += f"; {_fmt_probe(nas_probe)}"
        transfer_details["nas_probe"] = nas_probe.to_dict()
        checks["nas_probe"] = nas_probe.to_dict()

    entries = ledger.read_entries()
    quarantined_ops = sum(1 for e in entries if e.status == "quarantined_unwritable")
    canary = _load_canary(config)
    canary_details = _canary_details(canary, now)
    checks["immich_canary"] = canary_details
    delay = _load_delay(config, store, now)
    # Informational only: the delay never changes a status.
    delay_details = {} if delay is None else {NEW_PHOTO_DELAY: asdict(delay)}
    scan = load_scan_request(config.state_dir) if config.immich.scan_after_transfer else None
    scan_details = {} if scan is None else {LAST_SCAN_REQUEST: _scan_details(scan, now)}
    checks |= delay_details | scan_details
    bridge_status = (
        "warn"
        if quarantined_ops > 0
        or (canary and canary.warnings)
        or (scan is not None and scan.needs_attention)
        else "ok"
    )
    bridge_summary = (
        f"mode={config.immich.mode}; {len(entries)} ledger rows; "
        f"{quarantined_ops} quarantined ops; {_fmt_immich(canary, delay, scan, now)}"
    )
    if config.photos.writeback_disabled_reason:
        bridge_summary += f"; write-back off: {config.photos.writeback_disabled_reason}"

    if identity is None:
        identity = check_identity(config.state_dir, timeout=STATUS_TIMEOUT_SECONDS)
    freshness_status = (
        "warn"
        if lock_info.get("stale") or lock_info.get("long_running") or identity.is_drift
        else "ok"
    )
    drift_note = "; TCC drift: Python binary changed, run `cas doctor`" if identity.is_drift else ""
    freshness_summary = (
        f"lock_held={lock_info['held']} stale={lock_info['stale']} "
        f"long_running={lock_info['long_running']}{drift_note}"
    )
    try:
        pause = load_pause(config.state_dir, now_ts=now)
    except PauseStateError as exc:
        freshness_status = "warn"
        # Pause text comes first: SwiftBar and MCP cut long summaries.
        freshness_summary = f"{PAUSE_STATE_FILE} is unreadable or invalid; {freshness_summary}"
        checks["pause"] = {"error": str(exc)}
    else:
        if pause is not None:
            if pause.is_overdue(now):
                freshness_status = "warn"
            freshness_summary = f"{_fmt_pause(pause)}; {freshness_summary}"
            checks["pause"] = pause.to_dict()

    layers = (
        HealthLayerStatus(
            layer="spool",
            status=spool_status,
            summary=spool_summary,
            details=spool_details,
        ),
        HealthLayerStatus(
            layer="transfer",
            status=transfer_status,
            summary=transfer_summary,
            details=transfer_details,
        ),
        HealthLayerStatus(
            layer="bridge",
            status=bridge_status,
            summary=bridge_summary,
            details={
                "mode": config.immich.mode,
                "ledger_entries": len(entries),
                "quarantined_ops": quarantined_ops,
                "immich_canary": canary_details,
                **delay_details,
                **scan_details,
                "writeback_enabled": config.photos.writeback_enabled,
                "writeback_disabled_reason": config.photos.writeback_disabled_reason,
            },
        ),
        HealthLayerStatus(
            layer="freshness",
            status=freshness_status,
            summary=freshness_summary,
            details={**lock_info, "tcc_identity": identity.outcome.value},
        ),
    )
    overall = "warn" if any(layer.status != "ok" for layer in layers) else "ok"
    return HealthReport(overall=overall, generated_at=now, layers=layers, checks=checks)


def _fmt_days(days: float | None) -> str:
    return "never" if days is None else f"{days:.1f}d"


def _fmt_pause(pause: PauseState) -> str:
    """Summary prefix with the end time; the reason stays in `checks.pause`."""
    fields = pause.to_dict()
    text = f"paused_until={fields['paused_until']}"
    return text if pause.paused_until is not None else f"{text} since {fields['paused_at']}"


# Fixed wording per hold status; the text in the file is never shown.
_HOLD_REASONS = {
    "paused_power": "on battery or in Low Power Mode",
    "paused_network": "on a hotspot or in Low Data Mode",
}


def _fmt_hold(hold: ExportHold) -> str:
    """Summary prefix worded as a past event: the hold may be over when it is read."""
    text = f"exports held since {hold.first_held_at:%Y-%m-%d}"
    reason = _HOLD_REASONS.get(hold.status)
    return f"{text} ({reason})" if reason else text


def _hold_details(hold: ExportHold) -> dict[str, str]:
    fields = hold.to_dict()
    return {
        "reason": _HOLD_REASONS.get(hold.status, "unknown"),
        "first_held_at": fields["first_held_at"],
        "last_held_at": fields["last_held_at"],
    }


def _fmt_probe(probe: RemoteProbeResult) -> str:
    text = f"NAS probe={probe.state}"
    if probe.free_bytes is not None:
        text += f", remote free {probe.free_bytes / (1024**3):.1f} GiB"
    if probe.drift is not None:
        d = probe.drift
        text += (
            f", sample {d.state}: {d.checked} checked, {d.missing} missing, "
            f"{d.size_mismatch} size mismatch, {d.no_baseline} no baseline, "
            f"{d.not_verified} not verified, {_fmt_sidecars(d.sidecars)}"
        )
    return text + (" (partial)" if probe.partial else "")


def _fmt_sidecars(sidecars: SidecarCheckResult) -> str:
    text = f"sidecars {sidecars.state}"
    if sidecars.checked:
        text += f": {sidecars.changed} changed of {sidecars.checked} checked"
    if sidecars.changed:
        text += " (likely cause: an Immich library mounted read-write)"
    return text


def _api_bridge_runs(config: AppConfig) -> bool:
    """True when bridge ticks read assets from Immich and so refresh what they record."""
    return config.immich.mode == "immich_api" and config.photos.writeback_enabled


def _load_canary(config: AppConfig) -> ImmichCanary | None:
    """Recorded Immich mount canary, or None when no API bridge tick can refresh it."""
    return load_immich_canary(config.state_dir) if _api_bridge_runs(config) else None


def _load_delay(config: AppConfig, store: SyncStateStore, now: float) -> PhotoVisibility | None:
    """Delay of new photos, or None without readable records or a bridge that adds to them."""
    if not _api_bridge_runs(config):
        return None
    try:
        records = store.list_sent_photos()
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return None
    return measure_visibility(records.values(), now_ts=now) if records else None


def _fmt_duration(seconds: float) -> str:
    return f"{seconds / 3600:.1f} h" if seconds >= 3600 else f"{max(1, int(seconds // 60))} min"


def _fmt_delay(delay: PhotoVisibility | None) -> str:
    """Summary text of the delay; empty when there is nothing to show."""
    parts = []
    if delay is not None and delay.median_delay_seconds is not None:
        after = _fmt_duration(delay.median_delay_seconds)
        parts.append(f"new photos visible in Immich after {after}")
    if delay is not None and delay.oldest_not_seen_seconds is not None:
        parts.append(
            f"new photos not seen in Immich yet: {delay.not_seen_photos} "
            f"(oldest sent {_fmt_duration(delay.oldest_not_seen_seconds)} ago)"
        )
    return "; ".join(parts)


def _scan_details(scan: ScanRequest, now: float) -> dict[str, Any]:
    # No `state` or `status` key: this is history and must not count as a failed check.
    return {"outcome": scan.outcome, "age_seconds": max(0.0, now - scan.requested_at)}


def _fmt_scan(scan: ScanRequest | None, now: float) -> str:
    if scan is None:
        return ""
    age = _fmt_duration(max(0.0, now - scan.requested_at))
    return f"scan request: {scan.outcome}, {age} ago"


def _fmt_immich(
    canary: ImmichCanary | None,
    delay: PhotoVisibility | None,
    scan: ScanRequest | None,
    now: float,
) -> str:
    """Scan, delay and canary text. SwiftBar and MCP cut long summaries, so warnings come first."""
    parts = [
        (scan is not None and scan.needs_attention, _fmt_scan(scan, now)),
        (False, _fmt_delay(delay)),
        (canary is not None and bool(canary.warnings), _fmt_canary(canary, now)),
    ]
    parts.sort(key=lambda part: not part[0])  # stable: otherwise the order above
    return "; ".join(text for _, text in parts if text)


def _canary_details(canary: ImmichCanary | None, now: float) -> dict[str, Any]:
    if canary is None:
        return {"state": "not_available"}
    return {
        **asdict(canary),
        "match_rate": canary.match_rate,
        "age_seconds": max(0.0, now - canary.checked_at),
        "full_sweep_age_seconds": max(0.0, now - canary.full_sweep_at),
    }


def _fmt_canary(canary: ImmichCanary | None, now: float) -> str:
    if canary is None:
        return "Immich canary not available"
    age = f"checked {max(0.0, now - canary.checked_at) / 3600:.1f}h ago"
    if canary.full_sweep_at < canary.checked_at:
        age += f", full sweep {max(0.0, now - canary.full_sweep_at) / 3600:.1f}h ago"
    text = f"Immich canary {canary.state} ({age})"
    if not canary.warnings:
        return text
    at_least = "at least " if canary.offline_truncated else ""
    messages = {
        OFFLINE_SPIKE: (
            f"offline spike: {at_least}{canary.offline_count} offline vs {canary.live_count} live "
            "assets under external_root as of Immich's last library scan (daily by default); "
            "fix the mount before Immich empties them from its trash"
        ),
        PATH_MISMATCH: (
            f"path mismatch: only {canary.matched_count} of {canary.live_count} live assets "
            "match export.db; check external_root and the mount"
        ),
        NO_LIVE_ASSETS: (
            "no live assets under external_root: the mount is empty or wrong, "
            "or Immich has not scanned the library yet"
        ),
    }
    return "; ".join([text, *(messages[code] for code in canary.warnings)])


def run_doctor(
    config: AppConfig,
    *,
    redact: bool = False,
    probe_remote: bool = False,
    probe_immich: bool = False,
    runner: Runner | None = None,
    identity: IdentityComparison | None = None,
) -> dict[str, Any]:
    """Run local diagnostic checks and optionally scrub identifiers/secrets/UUIDs.

    SSH is only started when `probe_remote` is set, and that result is saved; otherwise the last
    saved result is shown as history and never affects a layer status. Immich is only contacted
    when `probe_immich` is set. The interpreter identity is only compared here, never saved: the
    read-only MCP server calls this function too.
    """
    if identity is None:
        identity = check_identity(config.state_dir)
    checks: dict[str, Any] = {}
    save_problem = ""
    try:
        checks["osxphotos_version"] = check_osxphotos_cli(
            xmp_person_names=config.spool.xmp_person_names
        )
    except CanaryFailedError as exc:
        checks["osxphotos_version"] = f"ERROR: {exc}"
    library_uuid: str | None = None
    try:
        meta = verify_photos_library_schema(config.photos.library_path)
        checks["photos_sqlite"] = f"ok (assets={meta['asset_count']})"
        library_uuid = str(meta.get("library_uuid") or "") or None
    except CanaryFailedError as exc:
        checks["photos_sqlite"] = f"ERROR: {exc}"
    checks["tcc_identity"] = doctor_check(identity)
    checks["network_policy"] = network_policy_check(config.state_dir, config.network)
    checks["profile_isolation"] = _isolation_check(config)
    checks["heartbeat"] = _heartbeat_check(config)
    if probe_immich:
        checks["immich_account"] = _immich_account_check(config, redact=redact)
        checks["immich_api"] = _immich_api_check(config)
        checks["immich_scan_key"] = _immich_scan_key_check(config)
        checks.update(_exposure_checks(config, library_uuid, redact=redact))
    nas_probe = (
        remote_probe.probe_remote(config, library_uuid, runner=runner) if probe_remote else None
    )
    if nas_probe is not None:
        save_problem = remote_probe.save_probe(config.state_dir, nas_probe)
    if redact and nas_probe is not None and nas_probe.drift is not None:
        nas_probe = replace(nas_probe, drift=redact_drift(nas_probe.drift))
    report = evaluate_health(config, nas_probe=nas_probe, identity=identity).to_dict()
    existing = report.get("checks")
    checks = {**(existing if isinstance(existing, dict) else {}), **checks}
    if nas_probe is None:
        checks[LAST_PROBE_CHECK] = _last_probe_check(config, report["generated_at"])
    else:
        _add_hints(checks["nas_probe"], probe_hints(nas_probe))
        if save_problem:
            checks["nas_probe"]["save_problem"] = save_problem
    canary = checks.get("immich_canary", {})
    _add_hints(canary, canary_hints(canary.get("warnings", ())))
    if not config.immich.scan_after_transfer:  # with it on, an hourly scan is not needed
        delay = checks.get(NEW_PHOTO_DELAY, {})
        _add_hints(delay, delay_hints(delay.get("median_delay_seconds")))
    if LAST_SCAN_REQUEST in checks:
        last_scan = checks[LAST_SCAN_REQUEST]
        _add_hints(last_scan, scan_hints(last_scan["outcome"]))
    report["checks"] = checks
    if redact:
        return dict(_redact_obj(report, _configured_literals(config)))
    return report


_UNSENDABLE_HINT = (
    "The request could not be sent; check immich.url and that the API key has no "
    "unusual characters."
)


_ACCOUNT_DENIED_HINT = (
    "The API key lacks the user.read permission (HTTP 403). Syncing does not need it, "
    "so the key can still work; add user.read to see the account."
)
_NO_ACCOUNT_HINT = "The answer was not an Immich account; check that immich.url points to Immich."
_VERSION_DENIED_HINT = (
    "The version request was refused (HTTP 401 or 403). Immich needs no API key for it, so check "
    "for a proxy in front of Immich that asks for a login."
)
_NO_VERSION_HINT = "The answer was not an Immich version; check that immich.url points to Immich."
_SEARCH_DENIED_HINT = (
    "The API key lacks the asset.read permission (HTTP 403), which syncing needs too; add it in "
    "Immich."
)
_BAD_SEARCH_HINT = (
    "The search in Immich could not be completed; check that immich.url points to Immich and "
    "that the API key has no unusual characters."
)


def _immich_not_applicable(config: AppConfig) -> dict[str, str]:
    hint = f"immich.mode is {config.immich.mode}, so no Immich API key is used."
    return {"state": "not_applicable", "hint": hint}


def _immich_account_check(config: AppConfig, *, redact: bool) -> dict[str, str]:
    """Doctor entry for the Immich account that owns the configured API key."""
    if config.immich.mode != "immich_api":
        return _immich_not_applicable(config)
    try:
        api_key = resolve_config_api_key(config)
    except (CloudAlbumSyncError, OSError, ValueError) as exc:
        return {"state": "no_key", "hint": f"No usable API key: {terminal_safe_text(exc)}"}
    if not api_key:
        hint = "No Immich API key is stored for this configuration; see secrets_file in its config."
        return {"state": "no_key", "hint": hint}
    try:
        with ImmichClient(
            config.immich.url, api_key, timeout_seconds=config.immich.request_timeout_seconds
        ) as client:
            user = client.get_current_user()
    except ImmichApiError as exc:
        return _immich_failure(exc, denied=_ACCOUNT_DENIED_HINT, malformed=_NO_ACCOUNT_HINT)
    except (httpx.InvalidURL, TypeError, ValueError):
        return {"state": "error", "hint": _UNSENDABLE_HINT}
    digest = hashlib.sha256(user.id.encode("utf-8", "replace")).hexdigest()
    check = {
        "state": "ok",
        "hint": "Check that this account owns the Immich external library of this configuration.",
        # Hash of the random account id, never of the email, which could be guessed.
        "fingerprint": digest[:12],
    }
    if not redact:
        for field, value in (("name", user.name), ("email", user.email)):
            check[field] = terminal_safe_text(value).replace(api_key, "<REDACTED>")
    return check


def _immich_api_check(config: AppConfig) -> dict[str, Any]:
    """Doctor entry that compares the Immich version with the tested range (ADR-0009)."""
    tested = {
        "oldest_tested": _dotted(OLDEST_TESTED_VERSION),
        "newest_tested": _dotted(NEWEST_TESTED_VERSION),
    }
    if config.immich.mode != "immich_api":
        return {**_immich_not_applicable(config), **tested}
    try:
        # The route needs no key, so none is looked up or sent.
        with ImmichClient(
            config.immich.url, "", timeout_seconds=config.immich.request_timeout_seconds
        ) as client:
            version = client.get_server_version()
    except ImmichApiError as exc:
        failure = _immich_failure(exc, denied=_VERSION_DENIED_HINT, malformed=_NO_VERSION_HINT)
        if exc.status_code in (401, 403):  # says nothing about the API key
            failure = {"state": "error", "hint": _VERSION_DENIED_HINT}
        return {**failure, **tested}
    except (httpx.InvalidURL, TypeError, ValueError):
        return {"state": "error", "hint": _UNSENDABLE_HINT, **tested}
    state = _version_state(version)
    check: dict[str, Any] = {"state": state, "server_version": _dotted(version), **tested}
    _add_hints(check, version_hints(state))
    return check


def _version_state(version: tuple[int, ...]) -> Literal["ok", "newer", "older"]:
    """Compare major and minor only: a newer patch release counts as tested."""
    if version[:2] > NEWEST_TESTED_VERSION[:2]:
        return "newer"
    return "older" if version[:2] < OLDEST_TESTED_VERSION[:2] else "ok"


def _dotted(version: tuple[int, ...]) -> str:
    return ".".join(map(str, version))


def _immich_failure(exc: ImmichApiError, *, denied: str, malformed: str) -> dict[str, str]:
    """State and fixed hint for a failed request; the error text could quote the API key."""
    cause = exc.__cause__
    if exc.status_code == 401:
        state, hint = "rejected", "Immich rejected the API key (HTTP 401); create a new one."
    elif exc.status_code == 403:
        state, hint = "not_permitted", denied
    elif isinstance(cause, (httpx.LocalProtocolError, httpx.UnsupportedProtocol)):
        state, hint = "error", _UNSENDABLE_HINT
    elif isinstance(cause, httpx.TransportError):
        state = "unreachable"
        hint = "Could not connect to Immich; check immich.url, the network and the certificate."
    elif exc.status_code is not None and exc.status_code >= 400:
        state = "error"
        hint = f"Immich answered HTTP {exc.status_code}; check immich.url and the server log."
    else:
        state, hint = "error", malformed
    return {"state": state, "hint": hint}


def _immich_scan_key_check(config: AppConfig) -> dict[str, Any]:
    """Doctor entry for the scan key; it holds fixed text only and never requests a scan."""
    if not config.immich.scan_after_transfer:
        return _scan_key_entry("not_applicable")
    api_key = usable_scan_key(config)
    if api_key is None:
        return _scan_key_entry("no_key")
    try:
        with ImmichClient(
            config.immich.url, api_key, timeout_seconds=config.immich.request_timeout_seconds
        ) as client:
            return _test_scan_key(client, config.immich.external_root)
    except ImmichApiError as exc:
        outcome = failure_outcome(exc)
        # Every key may read its own permissions, so a 403 from there is no known problem.
        return _scan_key_entry(outcome if outcome in ("rejected", "unreachable") else "error")
    except (httpx.InvalidURL, TypeError, ValueError):
        return _scan_key_entry("error")


def _test_scan_key(client: ImmichClient, external_root: str) -> dict[str, Any]:
    """Check permissions, administrator and library match; other failures raise."""
    granted = client.get_api_key_permissions()
    missing = [] if "all" in granted else [p for p in _SCAN_PERMISSIONS if p not in granted]
    if missing:
        return {**_scan_key_entry("missing_permission"), "missing": missing}
    try:
        library = find_library(client.list_libraries(), external_root)
    except ImmichApiError as exc:
        if exc.status_code == 403:
            return _scan_key_entry("not_admin")
        raise
    if not isinstance(library, ImmichLibrary):
        return _scan_key_entry(library)
    check = _scan_key_entry("ok")
    if not granted <= set(_SCAN_PERMISSIONS):
        _add_hints(check, scan_hints("broad_key"))
    return check


def _scan_key_entry(state: ScanKeyState) -> dict[str, Any]:
    check: dict[str, Any] = {"state": state}
    _add_hints(check, scan_hints(state))
    return check


@dataclass(frozen=True)
class _ExternalScan:
    """One scan of the external library, shared by both exposure checks."""

    exported: frozenset[str]
    records: tuple[dict[str, Any], ...]


def _exposure_checks(
    config: AppConfig, library_uuid: str | None, *, redact: bool
) -> dict[str, dict[str, Any]]:
    """Doctor entries for hidden and deleted photos that Immich shows; writes nothing.

    `redact` leaves out every number.
    """
    checks = _exposures(config, library_uuid)
    if redact:
        return {
            name: {key: check[key] for key in ("state", "hint")} for name, check in checks.items()
        }
    return checks


def _exposures(config: AppConfig, library_uuid: str | None) -> dict[str, dict[str, Any]]:
    """Compare the saved snapshot and local manifest with one scan of the external library."""
    if config.immich.mode != "immich_api":
        return {
            name: dict(_immich_not_applicable(config))
            for name in ("hidden_exposure", "deleted_exposure")
        }
    # Read the time before the content: a replacement in between can only overstate the age.
    saved_at = snapshot_watermark(config.state_dir)
    hidden = _hidden_uuids(config.state_dir)
    gone = _gone_uuids(config.state_dir, library_uuid)
    scan: _ExternalScan | dict[str, Any] = {}
    if not (isinstance(hidden, str) and isinstance(gone, str)):
        scan = _scan_external(config)
    age = max(0, int(time.time() - saved_at))

    def entry(
        uuids: frozenset[str] | str,
        hints: Mapping[str, str],
        evaluate: Callable[..., HiddenExposure | DeletedExposure],
    ) -> dict[str, Any]:
        if isinstance(uuids, str):
            return {"state": uuids, "hint": hints[uuids]}
        if isinstance(scan, dict):
            return dict(scan)
        return evaluate(uuids, scan.exported, scan.records).to_check(age)

    return {
        "hidden_exposure": entry(hidden, EXPOSURE_HINTS, evaluate_exposure),
        "deleted_exposure": entry(gone, DELETED_HINTS, evaluate_deleted),
    }


def _scan_external(config: AppConfig) -> _ExternalScan | dict[str, Any]:
    """Every Immich asset that matches `export.db`, or the doctor entry that says why not."""
    index = _export_index(config)
    if isinstance(index, str):
        return _exposure_unknown(index)
    try:
        api_key = resolve_config_api_key(config)
    except (CloudAlbumSyncError, OSError, ValueError):
        api_key = None
    if not api_key:
        return _exposure_unknown("no_key")
    try:
        with ImmichClient(
            config.immich.url, api_key, timeout_seconds=config.immich.request_timeout_seconds
        ) as client:
            return _ExternalScan(index.uuids, tuple(_matched_assets(client, config, index)))
    except ImmichApiError as exc:
        return dict(_immich_failure(exc, denied=_SEARCH_DENIED_HINT, malformed=_BAD_SEARCH_HINT))
    except (httpx.InvalidURL, TypeError, ValueError):
        return {"state": "error", "hint": _BAD_SEARCH_HINT}


def _exposure_unknown(state: str) -> dict[str, Any]:
    return {"state": state, "hint": EXPOSURE_HINTS[state]}


def _hidden_uuids(state_dir: Path) -> frozenset[str] | str:
    """UUIDs of the hidden photos in the saved snapshot, or the state that says why not."""
    try:
        snapshot = load_mirror_snapshot(state_dir)
    except FileNotFoundError:
        return "no_snapshot"
    except KeyError:  # a row without the `hidden` field
        return "snapshot_outdated"
    except (OSError, ValueError, TypeError, AttributeError, UnsafePathError):
        return "snapshot_unreadable"
    if snapshot is None:
        return "snapshot_outdated"
    return frozenset(photo.uuid for photo in snapshot.photos if photo.hidden)


def _gone_uuids(state_dir: Path, library_uuid: str | None) -> frozenset[str] | str:
    """UUIDs of the archived photos that left the library, or the state that says why not.

    The manifest is read first: a photo restored in between is then in the newer snapshot.
    """
    try:
        with PinnedDir(state_dir) as pinned:
            manifest = read_manifest(pinned)
    except FileNotFoundError:
        return NO_MANIFEST
    except ArchiveManifestVersionError:
        return "manifest_unsupported"
    except (OSError, ArchiveManifestFormatError, UnsafePathError):
        return "manifest_unreadable"
    if library_uuid is None:
        return "library_unknown"
    if manifest.library_uuid.upper() != library_uuid.upper():
        return "other_library"
    try:
        present = load_snapshot_uuids(state_dir)
    except FileNotFoundError:
        return "no_snapshot"
    except (OSError, ValueError, TypeError, AttributeError, UnsafePathError):
        return "snapshot_unreadable"
    if not present:
        return "snapshot_empty"
    return frozenset(a.uuid for a in manifest.assets if not a.in_library) - present


def _export_index(config: AppConfig) -> ExportDbPathIndex | str:
    """Path index of `export.db`, or the state that says why there is none."""
    export_db = config.state_dir / "export.db"
    try:
        if not export_db.exists():
            return "no_export_db"
        return ExportDbPathIndex.from_export_db_copy(export_db, config.spool.dir)
    except (ImmichApiError, OSError):
        return "export_db_unreadable"


def _matched_assets(
    client: ImmichClient, config: AppConfig, index: ExportDbPathIndex
) -> Iterator[dict[str, Any]]:
    for asset in iter_external_assets(client, config.immich, strict=True):
        uuid = index.resolve(str(asset.get("originalPath", "")), config.immich.external_root)
        if uuid is not None:
            yield {"uuid": uuid, "visibility": asset.get("visibility")}


def _isolation_check(config: AppConfig) -> dict[str, Any]:
    """Doctor entry for paths shared with other profiles; it names settings, never paths."""
    report = check_isolation(config, load_config)
    if not report.applies:
        return {"status": "not_available"}
    check: dict[str, Any] = {"status": "ok"}
    if report.unchecked:
        check.update(status="WARN", not_checked=list(report.unchecked))
    if report.conflicts:
        check.update(status="ERROR", conflicts=[c.message for c in report.conflicts])
    return check


def _heartbeat_check(config: AppConfig) -> dict[str, Any]:
    """Doctor entry for the ping URLs and the last pings; it sends nothing and shows no URL.

    `state` stays benign, because a heartbeat problem must not block the first identity baseline.
    """
    provider = config.monitoring.provider
    if provider == "disabled":
        return {"state": "not_applicable", "provider": provider}
    commands: dict[str, dict[str, str | None]] = {}
    for command in HEARTBEAT_URL_VARS:
        entry: dict[str, str | None] = {"url": _ping_url_state(config, command)}
        record = load_record(config.state_dir, command, now_ts=time.time())
        if record is None:
            entry["last_outcome"] = None
        else:
            saved = record.to_dict()
            entry.update({f"last_{key}": saved[key] for key in ("outcome", "detail", "time")})
        commands[command] = entry
    urls = {entry["url"] for entry in commands.values()}
    findings = {
        "no_url": urls == {"missing"},
        "url_unreadable": "unreadable" in urls,
        "rejected": any(entry["last_outcome"] == "rejected" for entry in commands.values()),
    }
    state = "ok" if "stored" in urls else "not_available"
    check: dict[str, Any] = {"state": state, "provider": provider, **commands}
    _add_hints(check, heartbeat_hints(code for code, found in findings.items() if found))
    return check


def _ping_url_state(config: AppConfig, command: HeartbeatJob) -> str:
    try:
        url = resolve_heartbeat_url(config, command)
    except (CloudAlbumSyncError, OSError, ValueError):  # the text could name the secrets file
        return "unreadable"
    return "missing" if url is None else "stored"


def _last_probe_check(config: AppConfig, now: float) -> dict[str, Any]:
    saved = remote_probe.load_saved_probe(config.state_dir)
    if saved is None:
        return {"state": "not_available"}
    check = {**saved.to_dict(), "age_seconds": saved.age_seconds(now)}
    _add_hints(check, probe_hints(saved.result))
    return check


def _add_hints(check: dict[str, Any], hints: list[dict[str, str]]) -> None:
    if hints:
        check["hints"] = hints


def _configured_literals(config: AppConfig) -> dict[str, str]:
    """Configured NAS identifiers that generic redaction patterns cannot recognize."""
    path = config.nas.remote_path
    return {
        config.nas.host: "<HOST>",
        config.nas.user: "<USER>",
        path: "<REMOTE_PATH>",
        path.rstrip("/"): "<REMOTE_PATH>",
    }


# Fixed program-defined values that a NAS host or user name could match by coincidence.
_ENUM_KEYS = frozenset({"overall", "status", "layer", "state", "finding", "hint"})


def _redact_obj(value: Any, literals: dict[str, str]) -> Any:
    if isinstance(value, str):
        return redact_sensitive_text(redact_literal_tokens(value, literals))
    if isinstance(value, list):
        return [_redact_obj(item, literals) for item in value]
    if isinstance(value, dict):
        return {
            str(k): redact_sensitive_text(v)
            if k in _ENUM_KEYS and isinstance(v, str)
            else _redact_obj(v, literals)
            for k, v in value.items()
        }
    return value


@dataclass(frozen=True)
class ProfileHealth:
    """Redacted health of one configuration, or a short `error` when it has no report."""

    name: str
    report: HealthReport | None = None
    error: str = ""

    @property
    def overall(self) -> str:
        return "error" if self.report is None else self.report.overall

    def to_dict(self) -> dict[str, Any]:
        if self.report is None:
            return {"overall": self.overall, "error": self.error}
        return self.report.to_dict()


def existing_profiles() -> tuple[ProfileEntry, ...]:
    """Return the default config, if there is one, and every named profile."""
    try:
        entries = list_profiles()
    except (CloudAlbumSyncError, OSError) as exc:
        raise ConfigError(
            "The profiles folder could not be read; it must be a real folder, not a link, "
            "that you have access to"
        ) from exc
    return tuple(e for e in entries if e.name is not None or os.path.lexists(e.config_path))


def evaluate_profiles(entries: Sequence[ProfileEntry]) -> tuple[ProfileHealth, ...]:
    """Evaluate each configuration on its own, so a broken one never hides the others."""
    return tuple(_evaluate_profile(entry) for entry in entries)


def combined_overall(profiles: Sequence[ProfileHealth]) -> str:
    return "ok" if all(profile.overall == "ok" for profile in profiles) else "warn"


def _evaluate_profile(entry: ProfileEntry) -> ProfileHealth:
    name = entry.name or RESERVED_PROFILE_NAME
    literals: dict[str, str] = {}
    try:
        config = load_config(entry.config_path)
        folders = (config.state_dir, config.spool.dir, config.photos.library_path)
        literals = {**_configured_literals(config), **{str(path): "<PATH>" for path in folders}}
        return ProfileHealth(name, report=_redact_report(evaluate_health(config), literals))
    except Exception as exc:  # damaged state files raise many types, e.g. sqlite3.DatabaseError
        return ProfileHealth(name, error=_short_reason(exc, literals))


def _redact_report(report: HealthReport, literals: dict[str, str]) -> HealthReport:
    payload = _redact_obj(report.to_dict(), literals)
    layers = tuple(HealthLayerStatus(**layer) for layer in payload["layers"])
    return replace(report, layers=layers, checks=payload["checks"])


# A path in an error message can contain spaces, so it runs up to the next punctuation.
_ERROR_PATH_RE = re.compile(r"(?<!\S)/.*?(?=: |; |\. |$)")
# Messages end with the rejected setting (`Invalid SSH host: '...'`, `got '...'`).
_ERROR_VALUE_RE = re.compile(r"(: |, got )['\"\[{(].*$")


def _short_reason(exc: Exception, literals: dict[str, str]) -> str:
    """First line of an error without paths, rejected config values or NAS identifiers."""
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__  # the full text names the file
    # Later lines of a YAML error quote the config file.
    text = terminal_safe_text(next(iter(str(exc).splitlines()), ""))
    text = _ERROR_VALUE_RE.sub(r"\1<VALUE>", _ERROR_PATH_RE.sub("<PATH>", text))
    text = redact_sensitive_text(redact_literal_tokens(text, literals))
    if isinstance(exc, CloudAlbumSyncError) and text:
        return text
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _swiftbar_badge(overall: str) -> str:
    return "CAS OK" if overall == "ok" else "CAS !"


def _swiftbar_layers(report: HealthReport) -> list[str]:
    lines = []
    for layer in report.layers:
        icon = "OK" if layer.status == "ok" else "WARN"
        summary = swiftbar_safe_text(layer.summary)
        lines.append(f"[{icon}] {swiftbar_safe_text(layer.layer.title())}: {summary}")
    return lines


def render_swiftbar(report: HealthReport, *, action_prefix: Sequence[str] | None = None) -> str:
    """Render SwiftBar menu output with `|` and control characters neutralized.

    `action_prefix` is the argv start that runs `cas`; without it the menu has no actions.
    """
    lines = [_swiftbar_badge(report.overall), "---", *_swiftbar_layers(report)]
    if action_prefix is not None:
        # An invalid pause file (`error`) holds nothing, so only a saved end time counts.
        paused = "paused_until" in report.checks.get("pause", {})
        lines += ["---", *_swiftbar_actions(action_prefix, paused=paused)]
    return "\n".join(lines) + "\n"


def render_swiftbar_profiles(profiles: Sequence[ProfileHealth]) -> str:
    """Render one badge for all profiles and one menu section per profile."""
    lines = [_swiftbar_badge(combined_overall(profiles))]
    for profile in profiles:
        lines += ["---", f"{swiftbar_safe_text(profile.name)}: {profile.overall.upper()}"]
        if profile.report is None:
            lines.append(f"[ERROR] {swiftbar_safe_text(profile.error)}")
        else:
            lines += _swiftbar_layers(profile.report)
    return "\n".join(lines) + "\n"


def _swiftbar_actions(prefix: Sequence[str], *, paused: bool) -> list[str]:
    """Action lines built only from fixed text and the checked program path."""
    program, *module_args = prefix
    if not _SHELL_SAFE_PATH_RE.fullmatch(program):
        return [_UNSAFE_PATH_NOTE]
    # A paused flush does nothing, so it is not offered.
    first = (_RESUME_ACTION,) if paused else (_FLUSH_ACTION, _PAUSE_ACTION)
    lines = []
    for title, args in (*first, _DASHBOARD_ACTION):
        params = " ".join(f"param{i}={arg}" for i, arg in enumerate((*module_args, *args), start=1))
        lines.append(f"{title} | bash={program} {params} terminal=false refresh=true")
    return lines


def render_dashboard_html(report: HealthReport) -> str:
    """Render a static CSP-protected HTML dashboard with full escaping and zero inline JS."""
    template = (
        files("cloudalbumsync.templates").joinpath("dashboard.html").read_text(encoding="utf-8")
    )
    rows = []
    for layer in report.layers:
        status_cls = "ok" if layer.status == "ok" else "warn"
        rows.append(
            f'<tr class="{status_cls}">'
            f"<td>{html.escape(layer.layer.title(), quote=True)}</td>"
            f"<td>{html.escape(layer.status.upper(), quote=True)}</td>"
            f"<td>{html.escape(layer.summary, quote=True)}</td>"
            "</tr>"
        )
    return (
        template.replace("{{OVERALL}}", html.escape(report.overall.upper(), quote=True))
        .replace("{{OVERALL_CLASS}}", "ok" if report.overall == "ok" else "warn")
        .replace("{{MODE_LABEL}}", "SANDBOX DEMO" if report.sandbox else "LIVE STATUS")
        .replace("{{ROWS}}", "\n".join(rows))
    )


def write_dashboard(config: AppConfig) -> Path:
    """Write the current HTML dashboard to `state_dir` (mode 0600) and return its path."""
    page = render_dashboard_html(evaluate_health(config))
    try:
        with PinnedDir(config.state_dir, create=True) as pinned:
            return pinned.write_atomic(DASHBOARD_FILE, page, mode=0o600)
    except OSError as exc:
        raise CloudAlbumSyncError(f"Cannot write {DASHBOARD_FILE}: {exc}") from exc


def open_dashboard(path: Path) -> bool:
    """Open the dashboard in the default browser; False off macOS, where nothing is opened."""
    if sys.platform != "darwin":
        return False
    failure = f"Cannot open the dashboard at {path}"
    try:
        res = subprocess.run(
            [resolve_trusted_binary("open"), str(path)],
            check=False,
            timeout=15,
            capture_output=True,
        )
    except (OSError, subprocess.TimeoutExpired, UnsafePathError) as exc:
        raise CloudAlbumSyncError(failure) from exc
    if res.returncode != 0:
        raise CloudAlbumSyncError(failure)
    return True
