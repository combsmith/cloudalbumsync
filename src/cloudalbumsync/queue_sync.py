"""Exchange of `jsonl_queue` files with `immich.remote_sync_dir` on the NAS over SSH.

The bridge reads the write-back queue from there and sends back companion files, so that the
pipeline can tell what the bridge wrote from what a person curated. An unreachable NAS only causes
a warning. Warnings never contain hosts, paths or file content.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ._safe_io import PinnedDir, bounded_iter_jsonl
from .config import (
    BRIDGE_WRITES_COMPANION,
    SNAPSHOT_COMPANION,
    SNAPSHOT_META_COMPANION,
    WRITEBACK_ACK_COMPANION,
)
from .exceptions import MetadataBridgeError, UnsafePathError
from .immich import read_jsonl_queue
from .ledger import APPLIED_STATE_FILE, ProvenanceLedger
from .models import AppConfig, LedgerEntry
from .photos_jxa import SNAPSHOT_SHA_FILE, _load_snapshot_file, snapshot_watermark
from .transfer import build_rsync_cmd, build_ssh_cmd

COMPANION_SYNC_FILE = "companion_sync.json"
MAX_REMOTE_QUEUE_BYTES = 64 * 1024 * 1024

Runner = Callable[..., subprocess.CompletedProcess[str]]


def fetch_jsonl_queue_records(
    config: AppConfig, *, dry_run: bool, runner: Runner = subprocess.run
) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
    """Return the queue records and warnings, reading the queue on the NAS if one is configured.

    A dry run writes nothing. Otherwise the queue from the NAS replaces the local copy, which is
    used whenever the one on the NAS cannot be read.
    """
    queue_path = config.immich.queue_path
    if queue_path is None:
        return [], ()
    if not config.immich.remote_sync_dir:
        return read_jsonl_queue(queue_path), ()
    read_remote = _read_remote_queue if dry_run else _pull_remote_queue
    try:
        return read_remote(config, queue_path, runner), ()
    except MetadataBridgeError as exc:
        reason = str(exc)
    except (
        OSError,
        ValueError,  # damaged JSON or UTF-8
        RecursionError,  # JSON nested too deeply
        subprocess.SubprocessError,
        UnsafePathError,
    ) as exc:
        reason = type(exc).__name__  # the message can contain private names or paths
    warning = (
        f"The write-back queue could not be read from the NAS ({reason}); "
        "the local copy was used instead."
    )
    return read_jsonl_queue(queue_path), (warning,)


def _remote_file(config: AppConfig, name: str) -> str:
    return f"{config.immich.remote_sync_dir.rstrip('/')}/{name}"


def _run(config: AppConfig, cmd: list[str], runner: Runner) -> str:
    """Run an SSH or rsync command and return its output."""
    res = runner(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=config.nas.transfer_timeout_seconds,
        check=False,
    )
    if res.returncode != 0:
        raise MetadataBridgeError(f"exit={res.returncode}")
    return res.stdout


def _read_remote_queue(config: AppConfig, queue_path: Path, runner: Runner) -> list[dict[str, Any]]:
    cmd = build_ssh_cmd(config, ["stat", "-c", "%s", _remote_file(config, queue_path.name)])
    size_str = _run(config, cmd, runner).strip()
    try:
        size = int(size_str)
    except ValueError as exc:
        raise MetadataBridgeError(f"stat output not an integer: {size_str}") from exc
    if size > MAX_REMOTE_QUEUE_BYTES:
        raise MetadataBridgeError(f"remote queue exceeds {MAX_REMOTE_QUEUE_BYTES} bytes")
    cmd = build_ssh_cmd(config, ["cat", _remote_file(config, queue_path.name)])
    text = _run(config, cmd, runner)
    return list(bounded_iter_jsonl(io.StringIO(text), source="remote queue"))


def _pull_remote_queue(config: AppConfig, queue_path: Path, runner: Runner) -> list[dict[str, Any]]:
    """Replace the local queue with the one on the NAS once that is completely valid."""
    # rsync keeps the file mode of the NAS, so only the folder makes the staged file private.
    staging = f".queue-pull.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    with PinnedDir(queue_path.parent, create=True) as parent:
        try:
            with parent.subdir(staging, create=True) as staged:
                cmd = build_rsync_cmd(
                    config,
                    staged.path / queue_path.name,
                    _remote_file(config, queue_path.name),
                    whole_file=True,
                    pull=True,
                )
                _run(config, cmd, runner)
                file_path = staged.path / queue_path.name
                file_size = file_path.stat().st_size
                if file_size > MAX_REMOTE_QUEUE_BYTES:
                    raise MetadataBridgeError(f"remote queue exceeds {MAX_REMOTE_QUEUE_BYTES} bytes")
                with staged.open_text(queue_path.name) as stream:
                    records = list(bounded_iter_jsonl(stream, source="remote queue"))
                with staged.open_text(queue_path.name) as stream:
                    parent.write_atomic(
                        queue_path.name,
                        lambda out: shutil.copyfileobj(stream, out),
                        mode=0o600,
                    )
        finally:
            shutil.rmtree(queue_path.parent / staging, ignore_errors=True)
    return records


def push_queue_companions(
    config: AppConfig,
    ledger: ProvenanceLedger,
    *,
    queue_uuids: int,
    runner: Runner = subprocess.run,
) -> tuple[str, ...]:
    """Send the companion files to the NAS and return warnings.

    Never raises, because the Photos writes are already applied. Stops at the first failure, so an
    unreachable NAS costs one connection attempt.
    """
    try:
        _push_file(config, BRIDGE_WRITES_COMPANION, _jsonl(_bridge_write_rows(ledger)), runner)
        ack = {
            "acked_at": _utc_iso(time.time()),
            "applied_total": len(ledger.load_json_state(APPLIED_STATE_FILE, {})),
            "missing_total": len(ledger.load_parked_writes()),
            "queue_uuids": queue_uuids,
        }
        _push_file(config, WRITEBACK_ACK_COMPANION, _json_line(ack), runner)
        _push_changed_snapshot(config, runner)
    except MetadataBridgeError as exc:
        reason = str(exc)
    except Exception as exc:  # nosonar S1181 must not fail a finished write-back; redact the message
        reason = type(exc).__name__  # the message can contain private names or paths
    else:
        return ()
    return (
        f"The bridge companion files were not fully updated on the NAS ({reason}); "
        "the next bridge run tries again.",
    )


def _push_file(config: AppConfig, name: str, content: str, runner: Runner) -> None:
    """Stage one file in `state_dir` and send it; rsync replaces the remote file atomically."""
    with PinnedDir(config.state_dir) as state:
        try:
            staged = state.write_atomic(name, content, mode=0o600)
            cmd = build_rsync_cmd(
                config, staged, _remote_file(config, name), whole_file=True, ignore_times=True
            )
            _run(config, cmd, runner)
        except MetadataBridgeError as exc:
            raise MetadataBridgeError(f"{name}, {exc}") from exc
        finally:
            state.unlink(name)


def _bridge_write_rows(ledger: ProvenanceLedger) -> list[dict[str, Any]]:
    """Return the live bridge writes, then the completed album removals, in a stable order."""
    live: dict[tuple[str, str], tuple[LedgerEntry, float]] = {}
    for entry in ledger.read_entries():
        key = (entry.uuid, entry.op_hash)
        if entry.status not in ("pending_sqlite_visibility", "confirmed_in_sqlite"):
            live.pop(key, None)
            continue
        # Later rows of the same write only track its confirmation, so they keep its time.
        is_new_write = entry.status == "pending_sqlite_visibility" and entry.missed_cycles == 0
        known = live.get(key)
        applied_at = entry.timestamp if known is None or is_new_write else known[1]
        live[key] = (entry, applied_at)
    rows: list[dict[str, Any]] = [
        {
            "uuid": entry.uuid,
            "op_hash": entry.op_hash,
            "albums_added": list(entry.albums_added),
            "keywords_added": list(entry.keywords_added),
            "applied_at": _utc_iso(applied_at),
        }
        for _key, (entry, applied_at) in sorted(live.items(), key=lambda item: item[0])
    ]
    rows += [
        {"uuid": uid, "albums_removed": [album], "applied_at": _utc_iso(removed_at)}
        for uid, album, removed_at in ledger.completed_bridge_removals()
    ]
    return rows


def _push_changed_snapshot(config: AppConfig, runner: Runner) -> None:
    """Send the saved Photos snapshot, without person names, unless the NAS already has it."""
    with PinnedDir(config.state_dir) as state:
        if state.lstat(SNAPSHOT_SHA_FILE) is None:
            return
        digest = state.read_text(SNAPSHOT_SHA_FILE).strip()
        record = {"destination": _destination(config), "snapshot_sha256": digest}
        if _read_sync_record(state) == record:
            return
        try:
            snapshot = _load_snapshot_file(config.state_dir)
        except (OSError, ValueError, TypeError, AttributeError, UnsafePathError) as exc:
            # Never replace the copy on the NAS because of a missing or damaged file.
            raise MetadataBridgeError("the saved Photos snapshot is empty or damaged") from exc
        rows = (
            {
                "uuid": item.uuid,
                "original_filename": item.original_filename,
                "date": item.date,
                "albums": list(item.albums),
                "keywords": list(item.keywords),
                "favorite": item.favorite,
            }
            for _uid, item in sorted(snapshot.items())
        )
        meta = {
            "snapshot_sha256": digest,
            "snapshot_at": _utc_iso(snapshot_watermark(config.state_dir)),
            "photo_count": len(snapshot),
        }
        _push_file(config, SNAPSHOT_COMPANION, _jsonl(rows), runner)
        _push_file(config, SNAPSHOT_META_COMPANION, _json_line(meta), runner)
        state.write_atomic(COMPANION_SYNC_FILE, _json_line(record), mode=0o600)


def _destination(config: AppConfig) -> str:
    """Identify the NAS folder without storing its host or path in readable form."""
    raw = json.dumps([config.nas.host, config.nas.port, config.immich.remote_sync_dir])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _read_sync_record(state: PinnedDir) -> object:
    """Return the record of the last snapshot push, or None if it is missing or damaged."""
    try:
        return json.loads(state.read_text(COMPANION_SYNC_FILE))
    except (OSError, ValueError, UnsafePathError):
        return None


def _utc_iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat()


def _json_line(value: dict[str, Any]) -> str:
    return json.dumps(value, separators=(",", ":")) + "\n"


def _jsonl(rows: Iterable[dict[str, Any]]) -> str:
    return "".join(_json_line(row) for row in rows)
