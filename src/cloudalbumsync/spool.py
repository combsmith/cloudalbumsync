"""Phase 1 local APFS spooler wrapping `osxphotos export` with disk and stall guards."""

from __future__ import annotations

import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from importlib import resources
from pathlib import Path
from typing import Any

from ._safe_io import resolve_trusted_binary, sqlite_ro_uri
from .exceptions import SpoolError, UnsafePathError
from .models import AppConfig, FileStatStamp, SpoolRunResult
from .run_gate import HELD_STATUSES, RunGate
from .sync_db import (
    PROBLEM_UUIDS_FILE,
    SKIP_UUIDS_FILE,
    SyncStateStore,
    is_valid_uuid,
    load_current_signatures,
    load_export_signatures,
    save_export_signatures,
)
from .transfer import _normalize_export_relpath, capture_spool_manifest

_UUID_LOG_RE = re.compile(
    r"\b([0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})\b"
)
_SIZE_BYTES_RE = re.compile(r"size[=:]\s*(\d+)")
DISK_RECHECK_SECONDS = 30.0
GateCheck = Callable[[], RunGate]
DEFAULT_NETWORK_HOST = "www.icloud.com"
PERSON_FREE_TEMPLATE = "xmp_sidecar_no_persons.mako"


def dir_size_bytes(path: Path) -> int:
    """Return total size in bytes of regular files under `path`."""
    if not path.exists():
        return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            candidate = Path(root) / name
            try:
                st = candidate.lstat()
                if not os.path.islink(candidate):
                    total += st.st_size
            except OSError:
                continue
    return total


def check_disk_guard(config: AppConfig) -> tuple[bool, str]:
    """Pause spooling cleanly when APFS free space drops low or spool hits cap."""
    config.spool.dir.mkdir(parents=True, exist_ok=True)
    free_gb = shutil.disk_usage(config.spool.dir).free / (1024**3)
    spool_gb = dir_size_bytes(config.spool.dir) / (1024**3)
    if free_gb < config.spool.free_min_gb:
        return False, f"free disk {free_gb:.1f} GiB < minimum {config.spool.free_min_gb:.1f} GiB"
    if spool_gb >= config.spool.max_gb:
        return False, f"spool usage {spool_gb:.1f} GiB >= cap {config.spool.max_gb:.1f} GiB"
    return True, f"free={free_gb:.1f} GiB spool={spool_gb:.1f} GiB"


def default_network_probe(
    host: str = DEFAULT_NETWORK_HOST, port: int = 443, timeout: float = 3.0
) -> bool:
    """Check whether outbound iCloud connectivity is available before penalizing stalling UUIDs."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def person_free_template() -> Path:
    """Return the packaged XMP template without person data.

    Mako templates run code, so the path must never come from the config or `state_dir`.
    """
    path = Path(str(resources.files("cloudalbumsync.templates").joinpath(PERSON_FREE_TEMPLATE)))
    if not path.is_file():
        raise SpoolError(f"The XMP template is missing from this installation: {path}")
    return path


def _sidecar_options(config: AppConfig) -> list[str]:
    """Return the sidecar option; both variants write the same file, so never pass both."""
    if not config.spool.sidecar_xmp:
        return []
    if config.spool.xmp_person_names:
        return ["--sidecar", "XMP"]
    # `write_skipped` also updates the sidecar when only the metadata of a spooled photo changed.
    template = str(person_free_template())
    return ["--sidecar-template", template, "{filepath}.xmp", "write_skipped,strip_lines"]


def build_osxphotos_command(config: AppConfig, *, dry_run: bool = False) -> list[str]:
    """Construct the hardened `osxphotos export` command line."""
    osxphotos_bin = resolve_trusted_binary("osxphotos")
    export_db = config.state_dir / "export.db"
    skip_file = config.state_dir / SKIP_UUIDS_FILE
    problem_file = config.state_dir / PROBLEM_UUIDS_FILE
    template = config.spool.directory_template
    layout = ["--directory", template] if template else ["--export-by-date"]
    cmd = [
        osxphotos_bin,
        "export",
        str(config.spool.dir),
        "--library",
        str(config.photos.library_path),
        "--update",
        *layout,
        "--filename",
        config.spool.filename_template,
        "--download-missing",
        "--retry",
        "3",
        "--touch-file",
        "--exportdb",
        str(export_db),
    ]
    cmd.extend(_sidecar_options(config))
    if skip_file.exists() and skip_file.stat().st_size > 0:
        cmd.extend(["--skip-uuid-from-file", str(skip_file)])
    if problem_file.exists() and problem_file.stat().st_size > 0:
        cmd.extend(["--skip-uuid-from-file", str(problem_file)])
    if dry_run:
        cmd.append("--dry-run")
    if sys.platform == "darwin":
        try:
            caffeinate = resolve_trusted_binary("caffeinate")
            return [caffeinate, "-i", *cmd]
        except UnsafePathError:
            pass
    return cmd


def _adaptive_stall_timeout(last_line: str, config: AppConfig) -> int:
    match = _SIZE_BYTES_RE.search(last_line)
    if match and int(match.group(1)) >= config.spool.large_video_threshold_bytes:
        return config.spool.large_video_stall_seconds
    return config.spool.stall_timeout_seconds


def _terminate_process_group(proc: subprocess.Popen[str]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        proc.terminate()
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()


def _run_watched_attempt(
    cmd: list[str],
    log_path: Path,
    *,
    config: AppConfig,
    deadline: float,
    poll_interval: float,
    network_probe: Callable[[], bool],
    gate: GateCheck | None = None,
) -> tuple[str, str]:
    """Run one export attempt with `PYTHONUNBUFFERED=1` and zero-progress watchdog.

    Returns `(outcome, uuid_or_reason)` where outcome is one of:
    `ok`, `timeout_cap`, `paused_user`, `paused_power`, `paused_network`,
    `paused_disk_guard`, `stalled_online`, `stalled_offline`, `failed`.
    """
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    start_size = log_path.stat().st_size if log_path.exists() else 0
    last_size = start_size
    last_progress = time.monotonic()
    last_uuid = ""
    last_line = ""

    with log_path.open("a", encoding="utf-8") as log_fp:
        proc = subprocess.Popen(
            cmd,
            stdout=log_fp,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            text=True,
            start_new_session=True,
        )
        last_disk_check = time.monotonic()
        try:
            while proc.poll() is None:
                now = time.monotonic()
                if now >= deadline:
                    _terminate_process_group(proc)
                    return "timeout_cap", "max runtime cap reached"
                if now - last_disk_check >= DISK_RECHECK_SECONDS:
                    last_disk_check = now
                    # Before the disk guard: `sync` always transfers after a disk pause.
                    held = gate() if gate is not None else None
                    if held is not None and held.mode != "full":
                        _terminate_process_group(proc)
                        return held.status, held.detail
                    disk_ok, disk_detail = check_disk_guard(config)
                    if not disk_ok:
                        _terminate_process_group(proc)
                        return "paused_disk_guard", disk_detail
                cur_size = log_path.stat().st_size if log_path.exists() else last_size
                if cur_size > last_size:
                    last_line, found_uuid = _read_tail_info(log_path, last_size)
                    if found_uuid:
                        last_uuid = found_uuid
                    last_size = cur_size
                    last_progress = now
                else:
                    stall_limit = _adaptive_stall_timeout(last_line, config)
                    if now - last_progress >= stall_limit:
                        _terminate_process_group(proc)
                        if not network_probe():
                            return "stalled_offline", "network offline during download"
                        return "stalled_online", last_uuid
                time.sleep(poll_interval)
        finally:
            if proc.poll() is None:
                _terminate_process_group(proc)
        return ("ok", "") if proc.returncode == 0 else ("failed", f"exit={proc.returncode}")


def _read_tail_info(log_path: Path, offset: int) -> tuple[str, str]:
    try:
        with log_path.open("r", encoding="utf-8", errors="ignore") as fp:
            fp.seek(offset)
            chunk = fp.read()
    except OSError:
        return "", ""
    lines = [line for line in chunk.splitlines() if line.strip()]
    tail = lines[-1] if lines else ""
    matches = _UUID_LOG_RE.findall(chunk)
    return tail, (matches[-1].upper() if matches else "")


def _read_export_rows(
    export_db_path: Path, *, include_size: bool = False
) -> list[tuple[Any, Any, Any]]:
    """Read `export_data` once, in a single read-only snapshot."""
    if not export_db_path.is_file():
        return []
    try:
        conn = sqlite3.connect(sqlite_ro_uri(export_db_path), uri=True, timeout=10.0)
        try:
            conn.execute("PRAGMA query_only = ON;")
            if include_size:
                return list(conn.execute("SELECT uuid, filepath, dest_size FROM export_data"))
            return [
                (uid, path, None)
                for uid, path in conn.execute("SELECT uuid, filepath FROM export_data")
            ]
        finally:
            conn.close()
    except sqlite3.Error:
        return []


def _export_rows_in_spool(
    rows: list[tuple[Any, Any, Any]], spool_dir: Path
) -> list[tuple[str, str, Any]]:
    """Keep rows with a valid UUID and a path inside the spool, as (uuid, relpath, size)."""
    spool_resolved = spool_dir.resolve()
    valid: list[tuple[str, str, Any]] = []
    for raw_uuid, raw_path, size in rows:
        uid = str(raw_uuid).strip().upper()
        if not is_valid_uuid(uid):
            continue
        rel = _normalize_export_relpath(str(raw_path), spool_resolved)
        if rel is not None:
            valid.append((uid, rel, size))
    return valid


def _load_export_db_relpath_map(export_db_path: Path, spool_dir: Path) -> dict[str, str]:
    rows = _export_rows_in_spool(_read_export_rows(export_db_path), spool_dir)
    return {rel: uid for uid, rel, _size in rows}


def _load_finished_relpath_map(config: AppConfig) -> dict[str, str]:
    """Like `_load_export_db_relpath_map`, but only for assets fully exported before a stop.

    osxphotos records each file separately, after copying it, and writes an asset's sidecar last.
    A row alone proves nothing: a re-exported file keeps its old row while it is being replaced.
    So every recorded file must have its recorded size and, if enabled, an XMP must be recorded.
    """
    spool_dir = config.spool.dir
    rows = _export_rows_in_spool(
        _read_export_rows(config.state_dir / "export.db", include_size=True), spool_dir
    )
    recorded = {rel: uid for uid, rel, _size in rows}
    if not recorded:
        return {}
    sizes = {rel: size for _uid, rel, size in rows}
    manifest = capture_spool_manifest(spool_dir)
    unfinished: set[str] = set()
    with_xmp: set[str] = set()
    for relpath, uid in recorded.items():
        stamp = manifest.get(relpath)
        size = sizes.get(relpath)
        if (
            stamp is None
            or not isinstance(size, int)
            or isinstance(size, bool)
            or stamp.st_size != size
        ):
            unfinished.add(uid)
        if relpath.lower().endswith(".xmp"):
            with_xmp.add(uid)
    if config.spool.sidecar_xmp:
        unfinished |= set(recorded.values()) - with_xmp
    return {rel: uid for rel, uid in recorded.items() if uid not in unfinished}


def record_export_signatures(
    state_dir: Path,
    spool_dir: Path,
    *,
    pre_manifest: dict[str, FileStatStamp],
    pre_signatures: dict[str, tuple[float, str]],
    rel_to_uuid: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Bind Photos signatures to files created or updated during this export generation.

    `rel_to_uuid` limits which files may be bound; by default every file in `export.db` may be.
    """
    post_manifest = capture_spool_manifest(spool_dir)
    existing = load_export_signatures(state_dir)
    if rel_to_uuid is None:
        rel_to_uuid = _load_export_db_relpath_map(state_dir / "export.db", spool_dir)
    updated: dict[str, dict[str, Any]] = {}
    for relpath, stamp in post_manifest.items():
        if relpath in pre_manifest and pre_manifest[relpath] == stamp:
            prev = existing.get(relpath)
            if (
                prev is not None
                and prev.get("st_ino") == stamp.st_ino
                and prev.get("st_size") == stamp.st_size
                and prev.get("st_mtime_ns") == stamp.st_mtime_ns
                and prev.get("metadata_sig")
            ):
                updated[relpath] = prev
            continue
        uid = rel_to_uuid.get(relpath)
        if uid is None or uid not in pre_signatures:
            continue
        mod_ts, sig = pre_signatures[uid]
        if not sig:
            continue
        updated[relpath] = {
            "uuid": uid,
            "apple_mod_ts": mod_ts,
            "metadata_sig": sig,
            "st_ino": stamp.st_ino,
            "st_size": stamp.st_size,
            "st_mtime_ns": stamp.st_mtime_ns,
        }
    save_export_signatures(state_dir, updated)
    return updated


def run_spool_export(
    config: AppConfig,
    store: SyncStateStore,
    *,
    dry_run: bool = False,
    network_probe: Callable[[], bool] = default_network_probe,
    poll_interval: float = 2.0,
    gate: GateCheck | None = None,
) -> SpoolRunResult:
    """Execute Phase 1 local spool export with disk guard, dynamic skip list, and watchdog.

    `gate` is re-checked on the disk guard interval; a hold stops the export with the
    gate's status (`paused_user`, `paused_power` or `paused_network`).
    """
    ok, detail = check_disk_guard(config)
    if not ok:
        return SpoolRunResult(status="paused_disk_guard", detail=detail)

    pre_sigs = load_current_signatures(config.state_dir)
    pre_manifest = capture_spool_manifest(config.spool.dir)
    skip_count, problem_count = store.write_skip_and_problem_files(current_signatures=pre_sigs)
    log_path = config.state_dir / "export.log"
    deadline = time.monotonic() + config.spool.max_runtime_seconds
    quarantined: list[str] = []

    def _bind_exports(rel_to_uuid: dict[str, str] | None = None) -> None:
        if not dry_run:
            record_export_signatures(
                config.state_dir,
                config.spool.dir,
                pre_manifest=pre_manifest,
                pre_signatures=pre_sigs,
                rel_to_uuid=rel_to_uuid,
            )

    for attempt in range(1, config.spool.max_attempts + 1):
        cmd = build_osxphotos_command(config, dry_run=dry_run)
        outcome, info = _run_watched_attempt(
            cmd,
            log_path,
            config=config,
            deadline=deadline,
            poll_interval=poll_interval,
            network_probe=network_probe,
            gate=gate,
        )
        if outcome == "ok":
            _bind_exports()
            return SpoolRunResult(
                status="ok",
                attempts=attempt,
                quarantined_uuids=tuple(quarantined),
                skipped_count=skip_count,
                problem_count=problem_count,
                detail=detail,
            )
        if outcome in HELD_STATUSES:
            _bind_exports(_load_finished_relpath_map(config))
            return SpoolRunResult(
                status=outcome,
                attempts=attempt,
                quarantined_uuids=tuple(quarantined),
                skipped_count=skip_count,
                problem_count=problem_count,
                detail=info,
            )
        if outcome == "paused_disk_guard":
            return SpoolRunResult(
                status="paused_disk_guard",
                attempts=attempt,
                quarantined_uuids=tuple(quarantined),
                skipped_count=skip_count,
                problem_count=problem_count,
                detail=info,
            )
        if outcome == "timeout_cap":
            return SpoolRunResult(
                status="capped_runtime",
                attempts=attempt,
                quarantined_uuids=tuple(quarantined),
                skipped_count=skip_count,
                problem_count=problem_count,
                detail=info,
            )
        if outcome == "stalled_offline":
            return SpoolRunResult(
                status="paused_offline",
                attempts=attempt,
                quarantined_uuids=tuple(quarantined),
                skipped_count=skip_count,
                problem_count=problem_count,
                detail=info,
            )
        if outcome == "stalled_online":
            if info:
                rec = store.record_problem_strike(info, error="osxphotos stall watchdog timeout")
                if rec.quarantined:
                    quarantined.append(rec.uuid)
                skip_count, problem_count = store.write_skip_and_problem_files(
                    current_signatures=load_current_signatures(config.state_dir)
                )
            continue
        raise SpoolError(f"osxphotos export failed on attempt {attempt}: {info}")
    return SpoolRunResult(
        status="exhausted_attempts",
        attempts=config.spool.max_attempts,
        quarantined_uuids=tuple(quarantined),
        skipped_count=skip_count,
        problem_count=problem_count,
        detail="reached max_attempts after repeated online stalls",
    )
