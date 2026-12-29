"""Phase 2 NAS transfer using macOS openrsync flags, skip-list-before-prune, and TOCTOU safety."""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any

from ._safe_io import (
    PinnedDir,
    resolve_trusted_binary,
    sqlite_ro_uri,
    validate_remote_posix_path,
    validate_ssh_host,
    validate_ssh_user,
)
from .archive_manifest import (
    MANIFEST_NAME,
    MAX_MANIFEST_BYTES,
    ArchiveManifest,
    build_manifest,
    content_digest,
    decode_manifest,
    merge_manifests,
    read_manifest,
    write_manifest,
)
from .exceptions import (
    ArchiveManifestError,
    ArchiveManifestVersionError,
    RemoteLibraryMismatchError,
    SkipListAbortError,
    TransferError,
    UnsafePathError,
)
from .models import (
    AppConfig,
    FileExpectation,
    FileStatStamp,
    RemoteMarker,
    SyncedAssetRecord,
    TransferRunResult,
)
from .photos_jxa import load_saved_snapshot, snapshot_watermark
from .sync_db import (
    SyncStateStore,
    is_valid_uuid,
    load_current_signatures,
    load_export_signatures,
    save_export_signatures,
)

MARKER_FILENAME = ".cas-library.json"
LAST_BACKUP_STAMP = ".last_db_backup"
_HASH_CHUNK_BYTES = 1 << 20
SSH_CONNECTION_FAILED_EXIT = 255
MARKER_CHECK_TIMEOUT_SECONDS = 20
MANIFEST_UPLOAD_FILE = "cas-manifest.upload.json"
MANIFEST_READ_TIMEOUT_SECONDS = 600  # tens of MB for a large library, maybe over a slow link
RSYNC_EXCLUDES: tuple[str, ...] = (
    "--exclude=.DS_Store",
    "--exclude=._*",
    "--exclude=.osxphotos_export.db*",
    "--exclude=.*.tmp",
)


def _ssh_options(port: int) -> list[str]:
    return [
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=3",
        "-p",
        str(port),
    ]


def build_ssh_cmd(config: AppConfig, remote_argv: list[str]) -> list[str]:
    """Build a hardened SSH command without shell interpolation of operands."""
    ssh_bin = resolve_trusted_binary("ssh")
    user = validate_ssh_user(config.nas.user)
    host = validate_ssh_host(config.nas.host)
    remote_cmd = " ".join(shlex.quote(arg) for arg in remote_argv)
    return [ssh_bin, *_ssh_options(config.nas.port), "--", f"{user}@{host}", remote_cmd]


def build_ssh_config_query_cmd(host: str, user: str) -> list[str]:
    """Build `ssh -G`, which prints the resolved client configuration without connecting.

    No port is passed, so the output shows the port that `~/.ssh/config` sets for the host.
    """
    ssh_bin = resolve_trusted_binary("ssh")
    return [ssh_bin, "-G", "--", f"{validate_ssh_user(user)}@{validate_ssh_host(host)}"]


def build_rsync_cmd(
    config: AppConfig,
    src_dir: Path,
    remote_dest: str,
    *,
    whole_file: bool = False,
    ignore_times: bool = False,
    pull: bool = False,
) -> list[str]:
    """Build an openrsync-compatible command (no GNU `--info` or `--no-perms` flags).

    With `pull`, the direction is reversed: `remote_dest` is copied to the local `src_dir`.
    """
    rsync_bin = resolve_trusted_binary("rsync")
    ssh_bin = resolve_trusted_binary("ssh")
    user = validate_ssh_user(config.nas.user)
    host = validate_ssh_host(config.nas.host)
    dest_path = validate_remote_posix_path(remote_dest)
    rsh = " ".join(shlex.quote(tok) for tok in [ssh_bin, *_ssh_options(config.nas.port)])
    flags = (
        ["-a", "--whole-file"] if whole_file else ["-a", "--stats", "--partial", *RSYNC_EXCLUDES]
    )
    if ignore_times:
        flags.append("--ignore-times")
    remote = f"{user}@{host}:{dest_path}"
    local = f"{src_dir}/" if src_dir.is_dir() else str(src_dir)
    operands = [remote, local] if pull else [local, remote]
    cmd = [rsync_bin, *flags, "-e", rsh, "--", *operands]
    if whole_file and sys.platform == "darwin":
        try:
            return [resolve_trusted_binary("caffeinate"), "-i", *cmd]
        except UnsafePathError:
            pass
    return cmd


def _rsync_excluded(name: str) -> bool:
    """True when rsync skips this basename, so it must never enter the prune manifest."""
    return any(fnmatch.fnmatchcase(name, ex.removeprefix("--exclude=")) for ex in RSYNC_EXCLUDES)


def capture_spool_manifest(spool_dir: Path) -> dict[str, FileStatStamp]:
    """Snapshot transferable spool files before rsync for TOCTOU-safe post-transfer pruning."""
    manifest: dict[str, FileStatStamp] = {}
    if not spool_dir.exists():
        return manifest
    for root, dirs, files in os.walk(spool_dir, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            if _rsync_excluded(name):
                continue
            full = Path(root) / name
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if os.path.islink(full) or not os.path.isfile(full):
                continue
            rel = full.relative_to(spool_dir).as_posix()
            manifest[rel] = FileStatStamp(
                relpath=rel,
                st_ino=st.st_ino,
                st_size=st.st_size,
                st_mtime_ns=st.st_mtime_ns,
            )
    return manifest


def remote_marker_path(remote_dir: str) -> str:
    """Return the validated `.cas-library.json` path inside a validated remote directory."""
    return validate_remote_posix_path(f"{remote_dir.rstrip('/')}/{MARKER_FILENAME}")


def parse_remote_marker(res: subprocess.CompletedProcess[str]) -> RemoteMarker:
    """Classify a remote `cat <marker>` result without side effects."""
    if res.returncode == 0 and not (res.stdout or "").strip():
        return RemoteMarker(state="corrupt", detail="empty marker file")
    if res.returncode == 0:
        try:
            payload = json.loads(res.stdout)
        except json.JSONDecodeError as exc:
            return RemoteMarker(state="corrupt", detail=str(exc))
        remote_uuid = payload.get("library_uuid") if isinstance(payload, dict) else None
        if not isinstance(remote_uuid, str) or not remote_uuid.strip():
            return RemoteMarker(state="unidentified")
        return RemoteMarker(state="present", library_uuid=remote_uuid)

    stderr = (res.stderr or "").strip()
    if (res.returncode != 0 and stderr and "no such file" not in stderr.lower()) or (
        res.returncode not in (0, 1)
    ):
        return RemoteMarker(state="unreadable", returncode=res.returncode)
    return RemoteMarker(state="missing", returncode=res.returncode)


def read_remote_library_marker(
    config: AppConfig,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    timeout: float = 20,
) -> RemoteMarker:
    """Read (never create) the remote library marker over hardened SSH."""
    remote_dir = validate_remote_posix_path(config.nas.remote_path)
    cat_cmd = build_ssh_cmd(config, ["cat", remote_marker_path(remote_dir)])
    res = runner(
        cat_cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return parse_remote_marker(res)


def _nested_conflict(folder: str, reason: str) -> RemoteLibraryMismatchError:
    return RemoteLibraryMismatchError(
        f"NAS folder {folder!r} {reason}, and nas.remote_path is nested with it. Nothing was "
        "copied. Set nas.remote_path to a separate folder for each library, such as "
        "<remote_root>/<name>."
    )


def _check_nested_marker(
    config: AppConfig,
    folder: str,
    library_uuid: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Refuse when `folder` holds a marker that does not name this library."""
    try:
        res = runner(
            build_ssh_cmd(config, ["cat", remote_marker_path(folder)]),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=MARKER_CHECK_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise TransferError(
            f"SSH connection timed out while checking NAS folder {folder!r}"
        ) from exc
    if res.returncode == SSH_CONNECTION_FAILED_EXIT:
        raise TransferError(f"SSH connection lost while checking NAS folder {folder!r}")

    marker = parse_remote_marker(res)
    if marker.state == "present" and marker.library_uuid != library_uuid:
        raise _nested_conflict(folder, "belongs to another Photos library")
    if marker.state == "corrupt":
        raise _nested_conflict(folder, f"has a corrupt {MARKER_FILENAME}")
    if marker.state == "unreadable":
        raise _nested_conflict(folder, f"has a {MARKER_FILENAME} that cannot be read")
    if marker.state == "unidentified":
        raise _nested_conflict(folder, f"has a {MARKER_FILENAME} that does not identify a library")


def _list_subfolder_markers(
    config: AppConfig,
    remote_dir: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[list[str], str]:
    """List folders directly below `remote_dir` that hold a marker, plus any failure reason."""
    # `-L` follows symlinked remote_dir and children; maxdepth 2 prevents cycles and deep walks.
    depth = ["-mindepth", "2", "-maxdepth", "2"]
    find_cmd = build_ssh_cmd(config, ["find", "-L", remote_dir, *depth, "-name", MARKER_FILENAME])
    failure = ""
    try:
        res = runner(
            find_cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=MARKER_CHECK_TIMEOUT_SECONDS,
            check=False,
        )
        stdout = res.stdout or ""
        if res.returncode != 0:
            failure = f"exit={res.returncode}"
    except subprocess.TimeoutExpired as exc:
        # Partial output is bytes on POSIX even with text=True.
        partial = exc.stdout or ""
        stdout = partial.decode("utf-8", "replace") if isinstance(partial, bytes) else partial
        failure = "timed out"
    suffix = f"/{MARKER_FILENAME}"
    folders = [ln.removesuffix(suffix) for ln in stdout.splitlines() if ln.endswith(suffix)]
    return folders, failure


def _is_direct_subfolder(folder: str, remote_dir: str) -> bool:
    try:
        safe = validate_remote_posix_path(folder)
    except UnsafePathError:
        return False
    return PurePosixPath(safe).parent == PurePosixPath(remote_dir)


def _physical_path(
    config: AppConfig,
    remote_dir: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> str | None:
    """Resolve symlinks on the NAS; fail closed unless `readlink -f` is unsupported."""
    try:
        res = runner(
            build_ssh_cmd(config, ["readlink", "-f", remote_dir]),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=MARKER_CHECK_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise TransferError(
            f"SSH connection timed out while resolving NAS path {remote_dir!r}"
        ) from exc
    if res.returncode != 0:
        stderr = (res.stderr or "").lower()
        if res.returncode == 127 or "illegal option" in stderr or "invalid option" in stderr:
            return None
        raise TransferError(
            f"Failed to resolve physical NAS path for {remote_dir!r} (exit={res.returncode})"
        )
    lines = (res.stdout or "").splitlines()
    if not lines:
        return None
    try:
        return validate_remote_posix_path(lines[-1].strip())
    except UnsafePathError as exc:
        raise TransferError(f"Resolved physical NAS path for {remote_dir!r} is unsafe") from exc


def _ancestor_dirs(
    config: AppConfig,
    remote_dir: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> list[str]:
    """Logical and physical ancestors of `remote_dir`, nearest first, without the root."""
    paths = [remote_dir]
    physical = _physical_path(config, remote_dir, runner=runner)
    if physical and physical != remote_dir:
        paths.append(physical)
    out: list[str] = []
    for path in paths:
        for parent in PurePosixPath(path).parents:
            if parent != parent.parent and str(parent) not in out:
                out.append(str(parent))
    return out


def _verify_not_nested(
    config: AppConfig,
    remote_dir: str,
    library_uuid: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[str, ...]:
    """Refuse a folder nested with another library's folder; return listing warnings.

    The parent check is strict. The subfolder listing is best effort, because `find` exits
    non-zero on NAS system folders it cannot read even when it listed everything else.
    """
    for parent in _ancestor_dirs(config, remote_dir, runner=runner):
        _check_nested_marker(config, parent, library_uuid, runner=runner)

    folders, failure = _list_subfolder_markers(config, remote_dir, runner=runner)
    for folder in folders:
        if not _is_direct_subfolder(folder, remote_dir):
            raise _nested_conflict(
                folder, f"has a {MARKER_FILENAME} at a path that cannot be checked safely"
            )
        _check_nested_marker(config, folder, library_uuid, runner=runner)
    warnings: list[str] = []
    if failure:
        warnings.append(
            "Could not finish checking subfolders of nas.remote_path for other libraries "
            f"({failure})"
        )
    return tuple(warnings)


def verify_remote_library_marker(
    config: AppConfig,
    library_uuid: str,
    *,
    dry_run: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[str, ...]:
    """Confirm the NAS destination belongs to this library and is not nested with another.

    Returns warnings for checks that could not finish.
    """
    remote_dir = validate_remote_posix_path(config.nas.remote_path)
    marker_path = remote_marker_path(remote_dir)
    check_cmd = build_ssh_cmd(config, ["test", "-d", remote_dir])
    res = runner(
        check_cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20, check=False
    )
    if res.returncode != 0:
        raise TransferError(f"Remote NAS path unavailable or SSH failed: {remote_dir}")

    marker = read_remote_library_marker(config, runner=runner)
    if marker.state == "present":
        if marker.library_uuid != library_uuid:
            raise RemoteLibraryMismatchError(
                f"Remote NAS directory belongs to library {marker.library_uuid}, "
                f"not {library_uuid}. Configure a dedicated remote_path per macOS Photos library."
            )
        return _verify_not_nested(config, remote_dir, library_uuid, runner=runner)
    if marker.state == "corrupt":
        raise RemoteLibraryMismatchError(
            f"Corrupt remote marker {MARKER_FILENAME}: {marker.detail}"
        )
    if marker.state == "unidentified":
        raise RemoteLibraryMismatchError(
            f"Remote marker {MARKER_FILENAME} does not identify a library."
        )
    if marker.state == "unreadable":
        raise TransferError(
            f"Cannot read remote marker {MARKER_FILENAME} (exit={marker.returncode}); "
            "refusing to overwrite it"
        )

    warnings = _verify_not_nested(config, remote_dir, library_uuid, runner=runner)
    if dry_run:
        return warnings
    marker_json = json.dumps({"library_uuid": library_uuid, "created_at": time.time()})
    write_cmd = build_ssh_cmd(config, ["tee", marker_path])
    wres = runner(
        write_cmd,
        input=marker_json + "\n",
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if wres.returncode != 0:
        raise TransferError(f"Failed to initialize remote marker {MARKER_FILENAME}")
    return warnings


def _resolve_bound_signature(
    uid: str,
    relpaths: set[str],
    *,
    pre_manifest: dict[str, FileStatStamp],
    export_signatures: dict[str, dict[str, Any]],
) -> tuple[float, str]:
    bound: tuple[float, str] | None = None
    for rel in relpaths:
        stamp = pre_manifest.get(rel)
        entry = export_signatures.get(rel)
        if stamp is None or entry is None:
            return -1.0, ""
        if (
            str(entry.get("uuid", "")).upper() != uid
            or entry.get("st_ino") != stamp.st_ino
            or entry.get("st_size") != stamp.st_size
            or entry.get("st_mtime_ns") != stamp.st_mtime_ns
        ):
            return -1.0, ""
        sig = str(entry.get("metadata_sig", ""))
        if not sig:
            return -1.0, ""
        try:
            mod_ts = float(entry.get("apple_mod_ts", -1.0))
        except (TypeError, ValueError):
            return -1.0, ""
        if mod_ts < 0.0:
            return -1.0, ""
        candidate = (mod_ts, sig)
        if bound is None:
            bound = candidate
        elif bound != candidate:
            return -1.0, ""
    return bound if bound is not None else (-1.0, "")


def load_completed_export_records(
    export_db_path: Path,
    spool_dir: Path,
    transferred_relpaths: set[str],
    current_signatures: dict[str, tuple[float, str]] | None = None,
    *,
    pre_manifest: dict[str, FileStatStamp] | None = None,
    export_signatures: dict[str, dict[str, Any]] | None = None,
) -> list[SyncedAssetRecord]:
    """Read `export.db` read-only and return records only when every component is accounted for."""
    if not export_db_path.exists():
        raise SkipListAbortError(f"export.db missing at {export_db_path}; aborting spool prune")
    try:
        conn = sqlite3.connect(sqlite_ro_uri(export_db_path), uri=True, timeout=10.0)
        conn.execute("PRAGMA query_only = ON;")
        try:
            rows = conn.execute("SELECT uuid, filepath FROM export_data").fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise SkipListAbortError(f"Failed reading export.db ({exc}); aborting spool prune") from exc

    if not rows:
        raise SkipListAbortError("export.db returned zero rows; aborting spool prune")

    grouped: dict[str, set[str]] = {}
    spool_resolved = spool_dir.resolve()
    for raw_uuid, raw_path in rows:
        uid = str(raw_uuid).strip().upper()
        if not is_valid_uuid(uid):
            continue
        rel = _normalize_export_relpath(str(raw_path), spool_resolved)
        if rel is None:
            continue
        grouped.setdefault(uid, set()).add(rel)

    now = time.time()
    records: list[SyncedAssetRecord] = []
    for uid, relpaths in grouped.items():
        if not relpaths.issubset(transferred_relpaths):
            continue
        if export_signatures is not None and pre_manifest is not None:
            mod_ts, sig = _resolve_bound_signature(
                uid,
                relpaths,
                pre_manifest=pre_manifest,
                export_signatures=export_signatures,
            )
        else:
            mod_ts, sig = (current_signatures or {}).get(uid, (0.0, ""))
        records.append(
            SyncedAssetRecord(
                uuid=uid,
                apple_mod_ts=mod_ts,
                metadata_sig=sig,
                exported_relpaths=tuple(sorted(relpaths)),
                synced_at=now,
            )
        )
    return records


def _normalize_export_relpath(raw_path: str, spool_resolved: Path) -> str | None:
    candidate = Path(raw_path)
    if candidate.is_absolute():
        try:
            return candidate.resolve().relative_to(spool_resolved).as_posix()
        except ValueError:
            return None
    posix = candidate.as_posix()
    while posix.startswith("./"):
        posix = posix[2:]
    return posix


def changed_since_manifest(spool_dir: Path, pre_manifest: dict[str, FileStatStamp]) -> set[str]:
    """Return relpaths whose stat no longer matches the pre-rsync stamp (modified mid-transfer)."""
    changed: set[str] = set()
    for relpath, stamp in pre_manifest.items():
        try:
            st = os.lstat(spool_dir / relpath)
        except OSError:
            continue
        if (st.st_ino, st.st_size, st.st_mtime_ns) != (
            stamp.st_ino,
            stamp.st_size,
            stamp.st_mtime_ns,
        ):
            changed.add(relpath)
    return changed


def _safe_relpath_parts(relpath: str) -> tuple[str, ...] | None:
    parts = PurePosixPath(relpath).parts
    if not parts or any(p in ("", ".", "..", "/") for p in parts):
        return None
    return parts


def _hash_if_unchanged(root: PinnedDir, relpath: str, stamp: FileStatStamp) -> str | None:
    """SHA-256 of raw spool bytes, or None unless the file still matches its pre-rsync stamp."""
    parts = _safe_relpath_parts(relpath)
    if parts is None:
        return None
    matches = _stamp_matcher(stamp)
    handles: list[PinnedDir] = []
    try:
        cur = root
        for part in parts[:-1]:
            cur = cur.subdir(part, create=False)
            handles.append(cur)
        with cur.open_bytes(parts[-1]) as handle:
            if not matches(os.fstat(handle.fileno())):
                return None
            digest = hashlib.sha256()
            while chunk := handle.read(_HASH_CHUNK_BYTES):
                digest.update(chunk)
            if not matches(os.fstat(handle.fileno())):
                return None
        return digest.hexdigest()
    except (UnsafePathError, OSError):
        return None
    finally:
        for h in reversed(handles):
            h.close()


def build_file_expectations(
    spool_dir: Path,
    records: Sequence[SyncedAssetRecord],
    pre_manifest: dict[str, FileStatStamp],
    *,
    now_ts: float | None = None,
) -> list[FileExpectation]:
    """Baseline rows for every component of completed records (size/mtime from the manifest)."""
    now = time.time() if now_ts is None else now_ts
    by_relpath: dict[str, FileExpectation] = {}
    with PinnedDir(spool_dir.resolve()) as root:
        for rec in records:
            for rel in rec.exported_relpaths:
                stamp = pre_manifest[rel]
                digest = (
                    _hash_if_unchanged(root, rel, stamp)
                    if PurePosixPath(rel).suffix.lower() == ".xmp"
                    else None
                )
                by_relpath[rel] = FileExpectation(
                    relpath=rel,
                    uuid=rec.uuid,
                    st_size=stamp.st_size,
                    st_mtime_ns=stamp.st_mtime_ns,
                    xmp_sha256=digest,
                    recorded_at=now,
                )
    return list(by_relpath.values())


def _stamp_matcher(stamp: FileStatStamp) -> Callable[[os.stat_result], bool]:
    def _match(st: os.stat_result) -> bool:
        return (st.st_ino, st.st_size, st.st_mtime_ns) == (
            stamp.st_ino,
            stamp.st_size,
            stamp.st_mtime_ns,
        )

    return _match


def _prune_verified_spool_files(
    spool_dir: Path, pre_manifest: dict[str, FileStatStamp]
) -> tuple[set[str], int]:
    """Unlink verified files through O_NOFOLLOW-pinned directory descriptors."""
    pruned: set[str] = set()
    kept_changed = 0
    spool_resolved = spool_dir.resolve()
    if not spool_resolved.exists():
        return pruned, kept_changed
    with PinnedDir(spool_resolved) as root_pinned:
        for relpath, stamp in pre_manifest.items():
            parts = _safe_relpath_parts(relpath)
            if parts is None:
                kept_changed += 1
                continue
            handles: list[PinnedDir] = []
            try:
                cur = root_pinned
                for part in parts[:-1]:
                    nxt = cur.subdir(part, create=False)
                    handles.append(nxt)
                    cur = nxt
                filename = parts[-1]
                if cur.lstat(filename) is None:
                    continue
                if not cur.unlink_if_matches(filename, _stamp_matcher(stamp)):
                    kept_changed += 1
                    continue
                pruned.add(relpath)
            except (UnsafePathError, FileNotFoundError, OSError):
                kept_changed += 1
            finally:
                for handle in reversed(handles):
                    handle.close()
    _remove_empty_dirs(spool_resolved)
    return pruned, kept_changed


def prune_verified_spool_files(
    spool_dir: Path, pre_manifest: dict[str, FileStatStamp]
) -> tuple[int, int]:
    """Unlink only files whose current lstat still matches `(st_ino, st_size, st_mtime_ns)`."""
    pruned, kept_changed = _prune_verified_spool_files(spool_dir, pre_manifest)
    return len(pruned), kept_changed


def _remove_empty_dirs(root_dir: Path) -> None:
    if not root_dir.exists():
        return
    for current, _dirs, _files in os.walk(root_dir, topdown=False, followlinks=False):
        path = Path(current)
        if path == root_dir or os.path.islink(path):
            continue
        try:
            with PinnedDir(path.parent) as parent_pinned:
                parent_pinned.rmdir(path.name)
        except (OSError, UnsafePathError):
            continue


def _remove_person_names(snapshot: Path) -> None:
    """Empty the photo details and history in a copy of `export.db`, also in its unused space.

    osxphotos decides what to export again from `export_data`, so a restored copy needs neither.
    """
    conn = sqlite3.connect(snapshot, isolation_level=None)
    try:
        # The copy inherits WAL mode, where a failed checkpoint on close would go unnoticed and
        # leave the old rows in the main file, the only one that is sent.
        conn.execute("PRAGMA journal_mode=DELETE")
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        if "photoinfo" in tables:
            conn.execute("DELETE FROM photoinfo")
        if "history" in tables:
            conn.execute("DELETE FROM history")
        conn.execute("VACUUM")
    finally:
        conn.close()


def maybe_backup_export_db(
    config: AppConfig,
    library_uuid: str,
    *,
    now_ts: float | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleeper: Callable[[float], None] = time.sleep,
) -> str:
    """Create a consistent sqlite3 backup snapshot and rsync `--whole-file` after pruning.

    With `spool.xmp_person_names` off, the snapshot is sent only once its person names are removed.
    """
    export_db = config.state_dir / "export.db"
    if not export_db.exists():
        return "skipped_no_db"
    now = time.time() if now_ts is None else now_ts
    stamp_path = config.state_dir / LAST_BACKUP_STAMP
    if stamp_path.exists():
        try:
            last_ts = float(stamp_path.read_text(encoding="utf-8").strip())
            if now - last_ts < config.nas.db_backup_interval_days * 86400:
                return "skipped_fresh"
        except ValueError:
            pass

    db_size = export_db.stat().st_size
    free_bytes = shutil.disk_usage(config.state_dir).free
    required_free = max(2 * db_size, config.nas.min_free_backup_bytes)
    if free_bytes < required_free:
        return "deferred_low_disk"

    remote_dr_dir = validate_remote_posix_path(
        f"{config.nas.remote_path.rstrip('/')}/.cas-dr/{library_uuid}"
    )
    remote_dr_file = validate_remote_posix_path(f"{remote_dr_dir}/export.db")
    tmp_dir = Path(tempfile.mkdtemp(prefix="cas-db-bak-", dir=str(config.state_dir)))
    os.chmod(tmp_dir, 0o700)
    snapshot = tmp_dir / "export.db"
    try:
        src = sqlite3.connect(sqlite_ro_uri(export_db), uri=True, timeout=15.0)
        dst = sqlite3.connect(snapshot)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        if not config.spool.xmp_person_names:
            try:
                _remove_person_names(snapshot)
            except sqlite3.Error:
                return "failed_name_removal"

        mkdir_cmd = build_ssh_cmd(config, ["mkdir", "-p", remote_dr_dir])
        runner(
            mkdir_cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        rsync_cmd = build_rsync_cmd(config, snapshot, remote_dr_file, whole_file=True)
        for attempt in range(1, config.nas.db_backup_retries + 1):
            try:
                res = runner(
                    rsync_cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=config.nas.transfer_timeout_seconds,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                res = None
            if res is not None and res.returncode == 0:
                with PinnedDir(config.state_dir) as pinned:
                    pinned.write_atomic(LAST_BACKUP_STAMP, f"{now:.3f}\n", mode=0o600)
                return "ok"
            if attempt < config.nas.db_backup_retries:
                sleeper(config.nas.db_backup_retry_delay_seconds)
        return "failed_retries"
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@dataclass(frozen=True, slots=True)
class RemoteManifest:
    """Result of reading `cas-manifest.json` on the NAS.

    `state` is `present`, `missing` (or empty), `damaged`, `unsupported_version`, `unreadable`, or
    `unreachable`. Only `present` has a `manifest`, which can still belong to another library.
    """

    state: str
    manifest: ArchiveManifest | None = None


def remote_manifest_path(config: AppConfig) -> str:
    """Return the validated path of `cas-manifest.json` on the NAS."""
    return validate_remote_posix_path(f"{config.nas.remote_path.rstrip('/')}/{MANIFEST_NAME}")


def _run_bounded_cat(cmd: list[str], timeout: float) -> tuple[str, int, bytes, str]:
    """Run `cat` with a hard stdout byte cap and wall-clock timeout, reaping on abort."""
    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
    except OSError:
        return ("unreachable", SSH_CONNECTION_FAILED_EXIT, b"", "")
    timed_out = False

    def _kill() -> None:
        nonlocal timed_out
        timed_out = True
        proc.kill()

    timer = threading.Timer(timeout, _kill)
    timer.start()
    try:
        assert proc.stdout is not None and proc.stderr is not None
        data = proc.stdout.read(MAX_MANIFEST_BYTES + 1)
        if len(data) > MAX_MANIFEST_BYTES:
            proc.kill()
            proc.wait()
            return ("oversized", 0, b"", "")
        stderr = proc.stderr.read(4096).decode("utf-8", "replace")
        rc = proc.wait()
        if timed_out:
            return ("unreachable", SSH_CONNECTION_FAILED_EXIT, b"", "")
        return ("ok", rc, data, stderr)
    finally:
        timer.cancel()
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()


def read_remote_manifest(
    config: AppConfig,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    timeout: float = MANIFEST_READ_TIMEOUT_SECONDS,
) -> RemoteManifest:
    """Read and check the manifest on the NAS over hardened SSH, without changing anything."""
    cmd = build_ssh_cmd(config, ["cat", remote_manifest_path(config)])
    if runner is subprocess.run:
        status, returncode, raw_bytes, stderr = _run_bounded_cat(cmd, timeout)
        if status == "unreachable":
            return RemoteManifest("unreachable")
        if status == "oversized":
            return RemoteManifest("damaged")
    else:
        try:
            res = runner(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                # Keeps invalid bytes, so that the strict reader refuses them.
                encoding="utf-8",
                errors="surrogateescape",
                timeout=timeout,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            return RemoteManifest("unreachable")
        returncode = res.returncode
        stderr = res.stderr or ""
        raw_bytes = res.stdout.encode("utf-8", "surrogateescape")
    if returncode == SSH_CONNECTION_FAILED_EXIT:
        return RemoteManifest("unreachable")
    if returncode != 0:
        missing = "no such file" in stderr.lower()
        return RemoteManifest("missing" if missing else "unreadable")
    if not raw_bytes:
        return RemoteManifest("missing")
    try:
        manifest = decode_manifest(raw_bytes)
    except ArchiveManifestVersionError:
        return RemoteManifest("unsupported_version")
    except ArchiveManifestError:
        return RemoteManifest("damaged")
    return RemoteManifest("present", manifest)


class _ManifestSkipped(Exception):
    """Ends the manifest step with a status and a warning free of private names."""

    def __init__(self, status: str, warning: str) -> None:
        super().__init__(warning)
        self.status = status
        self.warning = warning


_UNTRUSTED_REASONS = {
    "missing": "changed while it was being read",
    "damaged": "is damaged",
    "unreadable": "cannot be read",
}


_REPLACE_HINT = "check it, or delete it on the NAS and sync again to create a new one"


def _untrusted(reason: str, fix: str = _REPLACE_HINT) -> _ManifestSkipped:
    return _ManifestSkipped(
        "skipped_untrusted_remote",
        f"{MANIFEST_NAME} on the NAS {reason} and was not replaced; {fix}",
    )


def _manifest_failed(reason: str) -> _ManifestSkipped:
    return _ManifestSkipped(
        "failed", f"{MANIFEST_NAME} was not updated on the NAS ({reason}); the next run tries again"
    )


def _remote_manifest_exists(
    config: AppConfig, runner: Callable[..., subprocess.CompletedProcess[str]]
) -> bool:
    """True when the NAS has a manifest that is not empty."""
    res = runner(
        build_ssh_cmd(config, ["test", "-s", remote_manifest_path(config)]),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=MARKER_CHECK_TIMEOUT_SECONDS,
        check=False,
    )
    if res.returncode not in (0, 1):
        raise _manifest_failed(f"SSH check, exit={res.returncode}")
    return res.returncode == 0


def _fetch_trusted_manifest(
    config: AppConfig,
    library_uuid: str,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> ArchiveManifest:
    """Read the manifest on the NAS, or stop the step because it must not be overwritten."""
    remote = read_remote_manifest(config, runner=runner)
    if remote.state == "unreachable":
        raise _manifest_failed("connection lost while reading it")
    if remote.state == "unsupported_version":
        raise _untrusted(
            "was written by a newer version of CloudAlbumSync", "update CloudAlbumSync"
        )
    if remote.manifest is None:
        raise _untrusted(_UNTRUSTED_REASONS[remote.state])
    if remote.manifest.library_uuid.upper() != library_uuid.upper():
        raise _untrusted("belongs to another Photos library")
    return remote.manifest


def read_local_manifest(state: PinnedDir, library_uuid: str) -> ArchiveManifest | None:
    """Return the local manifest, or None if it is missing, damaged or of another library."""
    try:
        manifest = read_manifest(state)
    except (OSError, ArchiveManifestError, UnsafePathError):
        return None
    return manifest if manifest.library_uuid.upper() == library_uuid.upper() else None


def _manifest_destination(config: AppConfig) -> str:
    """Identify the NAS folder without storing its host or path in readable form."""
    raw = json.dumps([config.nas.host, config.nas.port, remote_manifest_path(config)])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _read_uploaded_digest(state: PinnedDir, destination: str) -> str | None:
    """Digest of the last upload to `destination`.

    Empty after an upload that did not finish, None if nothing was uploaded there.
    """
    try:
        raw = json.loads(state.read_text(MANIFEST_UPLOAD_FILE))
    except (OSError, ValueError, UnsafePathError):
        return None
    if not isinstance(raw, dict) or raw.get("destination") != destination:
        return None
    digest = raw.get("digest")
    return digest if isinstance(digest, str) else None


def _save_uploaded_digest(state: PinnedDir, destination: str, digest: str) -> None:
    record = {"destination": destination, "digest": digest}
    state.write_atomic(MANIFEST_UPLOAD_FILE, json.dumps(record, sort_keys=True) + "\n")


def _upload_manifest(
    config: AppConfig, runner: Callable[..., subprocess.CompletedProcess[str]]
) -> None:
    """Send the local copy; rsync writes a temporary file and renames it over the old one."""
    source = config.state_dir / MANIFEST_NAME
    try:
        res = runner(
            build_rsync_cmd(
                config, source, remote_manifest_path(config), whole_file=True, ignore_times=True
            ),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=config.nas.transfer_timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise _manifest_failed("upload timed out") from None
    if res.returncode != 0:
        raise _manifest_failed(f"rsync, exit={res.returncode}")


def _sync_manifest(
    config: AppConfig,
    store: SyncStateStore,
    library_uuid: str,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> str:
    snapshot = load_saved_snapshot(config.state_dir)
    if not snapshot:
        return "skipped_no_snapshot"
    if any(item.album_paths is None for item in snapshot.values()):
        return "skipped_outdated_snapshot"

    destination = _manifest_destination(config)
    with PinnedDir(config.state_dir) as state:
        local = read_local_manifest(state, library_uuid)
        uploaded = None if local is None else _read_uploaded_digest(state, destination)
        on_nas = _remote_manifest_exists(config, runner)
        previous = local
        if on_nas and uploaded is None:
            # Not known to be our last upload: it may hold entries that exist nowhere else.
            remote = _fetch_trusted_manifest(config, library_uuid, runner)
            uploaded = content_digest(remote)
            previous = remote if local is None else merge_manifests(local, remote)

        manifest = build_manifest(
            library_uuid=library_uuid,
            generated_at=time.time(),
            synced=store.list_synced().values(),
            snapshot=snapshot,
            snapshot_ts=snapshot_watermark(config.state_dir),
            previous=previous,
            person_names=config.spool.xmp_person_names,
        )
        digest = content_digest(manifest)
        if previous is not None and content_digest(previous) == digest:
            manifest = replace(manifest, generated_at=previous.generated_at)
        if on_nas and uploaded == digest:
            if previous is not local:
                write_manifest(state, manifest)
                _save_uploaded_digest(state, destination, digest)
            return "unchanged"

        write_manifest(state, manifest)
        # An upload that fails may still have arrived, so the old digest no longer counts.
        _save_uploaded_digest(state, destination, "")
        _upload_manifest(config, runner)
        _save_uploaded_digest(state, destination, digest)
    return "ok"


def update_archive_manifest(
    config: AppConfig,
    store: SyncStateStore,
    library_uuid: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[str, tuple[str, ...]]:
    """Upload `cas-manifest.json` when its content changed or the NAS has none (ADR-0006).

    Returns the status and warnings, and never raises: the photos are already on the NAS.
    """
    try:
        return _sync_manifest(config, store, library_uuid, runner), ()
    except _ManifestSkipped as exc:
        return exc.status, (exc.warning,)
    except Exception as exc:  # any problem here must not fail a finished transfer
        # Only the type: the message can contain private names or paths.
        failed = _manifest_failed(type(exc).__name__)
        return failed.status, (failed.warning,)


def _record_sent_photos(store: SyncStateStore, records: Sequence[SyncedAssetRecord]) -> None:
    """Record newly sent photos and drop old records, without ever failing the transfer."""
    with contextlib.suppress(sqlite3.Error, OSError):
        store.add_new_sent_photos(records)
        store.delete_old_sent_photos(now_ts=time.time())


def run_transfer(
    config: AppConfig,
    store: SyncStateStore,
    *,
    library_uuid: str,
    dry_run: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleeper: Callable[[float], None] = time.sleep,
) -> TransferRunResult:
    """Execute Phase 2 transfer enforcing skip-list-before-prune and TOCTOU-safe cleanup."""
    warnings = verify_remote_library_marker(config, library_uuid, dry_run=dry_run, runner=runner)
    pre_manifest = capture_spool_manifest(config.spool.dir)
    if not pre_manifest:
        if not dry_run:
            _record_sent_photos(store, [])
        manifest_status, manifest_warnings = (
            ("dry_run", ())
            if dry_run
            else update_archive_manifest(config, store, library_uuid, runner=runner)
        )
        bak_status = (
            "dry_run"
            if dry_run
            else maybe_backup_export_db(config, library_uuid, runner=runner, sleeper=sleeper)
        )
        return TransferRunResult(
            status="empty_spool",
            db_backup_status=bak_status,
            manifest_status=manifest_status,
            warnings=warnings + manifest_warnings,
        )

    if dry_run:
        return TransferRunResult(
            status="dry_run",
            files_transferred=len(pre_manifest),
            manifest_status="dry_run",
            warnings=warnings,
        )

    rsync_cmd = build_rsync_cmd(config, config.spool.dir, config.nas.remote_path.rstrip("/") + "/")
    res = runner(
        rsync_cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=config.nas.transfer_timeout_seconds,
        check=False,
    )
    if res.returncode != 0:
        raise TransferError(
            f"rsync failed (exit={res.returncode}): {(res.stderr or res.stdout).strip()[:400]}"
        )

    export_db = config.state_dir / "export.db"
    signatures = load_current_signatures(config.state_dir)
    export_sigs = load_export_signatures(config.state_dir)
    records = load_completed_export_records(
        export_db,
        config.spool.dir,
        set(pre_manifest.keys()),
        signatures,
        pre_manifest=pre_manifest,
        export_signatures=export_sigs,
    )
    changed = changed_since_manifest(config.spool.dir, pre_manifest)
    pre_prune_changed = len(changed)
    records = [r for r in records if not changed.intersection(r.exported_relpaths)]
    prior_count = store.synced_count()
    # Must run first: afterwards every photo is in `synced_assets` and none counts as new.
    _record_sent_photos(store, records)
    updated = store.upsert_synced_assets(records)
    store.write_skip_and_problem_files(current_signatures=signatures, min_floor=prior_count)
    # Durable NAS baseline must be committed before any spool file is unlinked.
    store.replace_file_expectations(
        build_file_expectations(config.spool.dir, records, pre_manifest)
    )

    # Only prune files accounted for by a completed export record; the rest wait for a later run.
    accounted = {rel for rec in records for rel in rec.exported_relpaths}
    prune_manifest = {rel: st for rel, st in pre_manifest.items() if rel in accounted}
    pruned_rels, kept_changed = _prune_verified_spool_files(config.spool.dir, prune_manifest)
    if pruned_rels and export_sigs:
        remaining = {rel: ent for rel, ent in export_sigs.items() if rel not in pruned_rels}
        save_export_signatures(config.state_dir, remaining)
    manifest_status, manifest_warnings = update_archive_manifest(
        config, store, library_uuid, runner=runner
    )
    bak_status = maybe_backup_export_db(config, library_uuid, runner=runner, sleeper=sleeper)
    return TransferRunResult(
        status="ok",
        files_transferred=len(pre_manifest),
        files_pruned=len(pruned_rels),
        files_kept_changed=pre_prune_changed + kept_changed,
        synced_uuids_updated=updated,
        db_backup_status=bak_status,
        manifest_status=manifest_status,
        warnings=warnings + manifest_warnings,
    )
