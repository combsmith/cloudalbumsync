"""`cas migrate`: seed `state_dir` from an existing osxphotos + JSONL bridge setup.

Every input is read before anything is written. State that `cas` already has wins over imported
state, so a repeated import never hides an edit that is not exported yet. A dry run applies the
same import to a private temporary copy of the state.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import posixpath
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Iterator, Sequence
from dataclasses import astuple, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, TypedDict

from ._safe_io import (
    PinnedDir,
    _flush_and_sync_fd,
    bounded_iter_jsonl,
    is_timestamp,
    sqlite_ro_uri,
)
from .album_paths import normalize_album_name
from .exceptions import CloudAlbumSyncError, ConfigError
from .ledger import CONFIRMED_SNAPSHOT_FILE, LEDGER_FILE, ProvenanceLedger
from .lock import RunLock
from .models import (
    AppConfig,
    FileStatStamp,
    LedgerEntry,
    PhotoSnapshotItem,
    SyncedAssetRecord,
)
from .photos_jxa import SNAPSHOT_FILE, SNAPSHOT_SHA_FILE
from .reconciler import compute_op_hash
from .sync_db import (
    EXPORT_SIGNATURES_FILE,
    SYNC_STATE_DB_NAME,
    SyncStateStore,
    asset_signature,
    is_valid_uuid,
    load_current_signatures,
    load_export_signatures,
    save_export_signatures,
)
from .transfer import capture_spool_manifest

EXPORT_DB_FILE = "export.db"
PROBLEM_ERROR = "imported from legacy problem list"
MAX_UUID_LIST_BYTES = 64 << 20
_SQLITE_SIDE_FILES = ("-wal", "-journal")
_COPY_ATTEMPTS = 3
# Rows with one of these statuses changed nothing in Photos, so they prove no album ownership.
_FAILED_STATUSES = frozenset(
    {"dry_run", "error", "failed", "missing", "quarantined_unwritable", "skipped"}
)

_Signature = tuple[float, str]


class _MigrateCounts(TypedDict):
    export_uuids: int
    dedup_uuids: int
    problem_uuids: int
    snapshot_uuids: int
    ledger_entries_imported: int
    skip_uuids_total: int


class _MigrateSummary(TypedDict):
    dry_run: bool
    export_uuids: int
    dedup_uuids: int
    problem_uuids: int
    snapshot_uuids: int
    ledger_entries_imported: int
    skip_uuids_total: int


@dataclass(frozen=True)
class MigrateInputs:
    """The files given to `cas migrate`; each field is named like its flag."""

    export_db: Path | None = None
    dedup_uuids: Path | None = None
    problem_uuids: Path | None = None
    snapshot_jsonl: Path | None = None
    bridge_writes_jsonl: Path | None = None


@dataclass(frozen=True)
class _LegacyExport:
    relpaths: dict[str, set[str]]
    sizes: dict[str, int | None]
    photoinfo: dict[str, _Signature]
    install_from: Path | None  # None: `state_dir` already has these rows


@dataclass(frozen=True)
class _LegacySnapshot:
    items: dict[str, PhotoSnapshotItem]
    without_mod_ts: frozenset[str]


@dataclass
class _Write:
    """One legacy operation, less the albums that a later row removed again."""

    timestamp: float = 0.0
    albums: dict[str, str] = field(default_factory=dict)  # name -> Photos album id or ""
    keywords: dict[str, None] = field(default_factory=dict)
    favorite: bool | None = None
    removed_at: float = 0.0  # time of the latest later row that removed albums again


_WriteKey = tuple[str, str]  # UUID and op_hash


def run_migrate(
    config: AppConfig, inputs: MigrateInputs, *, dry_run: bool = False
) -> _MigrateSummary:
    """Import the legacy files into `state_dir` and return the counts of the JSON summary."""
    if not any(astuple(inputs)):
        raise ConfigError(
            "cas migrate needs at least one of --export-db, --dedup-uuids, --problem-uuids, "
            "--snapshot-jsonl and --bridge-writes-jsonl."
        )
    if not dry_run:
        with RunLock(config.state_dir, command="migrate"):
            return {"dry_run": False, **_import(config, inputs, config.state_dir)}
    with tempfile.TemporaryDirectory(prefix="cas-migrate-") as tmp:
        state = Path(tmp).resolve()
        _copy_state(config.state_dir, state, with_export_db=inputs.export_db is not None)
        return {"dry_run": True, **_import(config, inputs, state)}


def _import(config: AppConfig, inputs: MigrateInputs, state: Path) -> _MigrateCounts:
    """Read all inputs, then write them to `state` (the real `state_dir` or a copy of it)."""
    with tempfile.TemporaryDirectory(prefix=".cas-migrate-", dir=state) as work:
        export = _read_export(config, inputs.export_db, state, Path(work))
        dedup = _read_uuid_list(inputs.dedup_uuids, "--dedup-uuids")
        problems = _read_uuid_list(inputs.problem_uuids, "--problem-uuids")
        snapshot = _read_snapshot(inputs.snapshot_jsonl)
        writes = _read_bridge_writes(inputs.bridge_writes_jsonl)
        ledger = ProvenanceLedger(state)
        confirmed, recorded = _read_ledger_state(ledger)
        saved_signatures = load_current_signatures(state)

        if export.install_from is not None:
            _install_export_db(export.install_from, state)
        items = _with_mod_ts(snapshot, export.photoinfo, saved_signatures)
        if items:
            ledger.save_confirmed_snapshot({**items, **confirmed})
            _save_first_photos_snapshot(state, items)
        store = SyncStateStore(state)
        spool_manifest = capture_spool_manifest(config.spool.dir)
        newly_synced = _save_synced(
            store,
            export,
            items,
            saved_signatures,
            spool_manifest=spool_manifest,
            sidecar_xmp=config.spool.sidecar_xmp,
        )
        bindable = _bindable_records(
            store, export, spool_manifest, sidecar_xmp=config.spool.sidecar_xmp
        )
        _seed_export_signatures(
            state,
            spool_manifest,
            [*newly_synced, *bindable],
        )
        store.add_dedup_uuids(dedup)
        known_problems = {problem.uuid for problem in store.list_problem_assets()}
        for uid in sorted(problems - known_problems):
            store.record_problem_strike(uid, error=PROBLEM_ERROR)
        entries = [*_new_ledger_entries(writes, recorded), *_revoked_entries(writes, recorded)]
        ledger.append_entries(entries)
        skipped, _problems = store.write_skip_and_problem_files(
            current_signatures=load_current_signatures(state)
        )
    return {
        "export_uuids": len(export.relpaths),
        "dedup_uuids": len(dedup),
        "problem_uuids": len(problems),
        "snapshot_uuids": len(items),
        "ledger_entries_imported": len(entries),
        "skip_uuids_total": skipped,
    }


# --- Reading files ---------------------------------------------------------------------------


def _read_error_reason(exc: Exception) -> str:
    """Return a content-free reason so column values and paths never reach diagnostics."""
    if isinstance(exc, UnicodeDecodeError):
        return "invalid UTF-8 encoding"
    if isinstance(exc, OSError):
        return exc.strerror or "I/O error"
    if isinstance(exc, sqlite3.Error):
        code = getattr(exc, "sqlite_errorname", "")
        return f"SQLite error ({code})" if code else "invalid or damaged SQLite database"
    if isinstance(exc, json.JSONDecodeError):
        return f"invalid JSON at line {exc.lineno} column {exc.colno}"
    return str(exc)


@contextlib.contextmanager
def _reading(flag: str) -> Iterator[None]:
    """Name the flag, but neither the path nor any content, when its file cannot be read."""
    try:
        yield
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise CloudAlbumSyncError(
            f"{flag}: cannot read the file: {_read_error_reason(exc)}"
        ) from exc


def _locate(path: Path) -> tuple[Path, str]:
    """Return the resolved folder and the name; the file itself may not be a symlink."""
    absolute = Path(os.path.abspath(path.expanduser()))
    return absolute.parent.resolve(), absolute.name


def _warn_ignored(flag: str, count: int, reason: str) -> None:
    if count:
        logging.getLogger(__name__).warning(
            "Ignored %d rows of %s: %s",
            count,
            flag,
            reason,
            extra={"flag": flag, "count": count, "reason": reason},
        )


def _read_uuid_list(path: Path | None, flag: str) -> set[str]:
    """Read one UUID per line; blank lines and `#` comments are allowed."""
    if path is None:
        return set()
    folder, name = _locate(path)
    with _reading(flag), PinnedDir(folder) as pinned:
        text = pinned.read_text(name, encoding="utf-8-sig", max_bytes=MAX_UUID_LIST_BYTES)
    lines = [line.strip() for line in text.splitlines()]
    values = [line for line in lines if line and not line.startswith("#")]
    valid = [value.upper() for value in values if is_valid_uuid(value)]
    _warn_ignored(flag, len(values) - len(valid), "without a valid UUID")
    return set(valid)


def _iter_rows(path: Path, flag: str) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield the upper-case UUID and the content of each row that has a valid UUID."""
    folder, name = _locate(path)
    ignored = 0
    with _reading(flag), PinnedDir(folder) as pinned, pinned.open_text(name) as stream:
        for row in bounded_iter_jsonl(stream, source="line"):
            uid = str(row.get("uuid", "")).strip().upper()
            if is_valid_uuid(uid):
                yield uid, row
            else:
                ignored += 1
    _warn_ignored(flag, ignored, "without a valid UUID")


def _names(row: dict[str, Any], key: str) -> tuple[str, ...]:
    value = row.get(key)
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError(f"'{key}' must be a list")
    return tuple(str(name) for name in value if name is not None)


def _epoch(value: object) -> float | None:
    """Convert a number, a numeric string or an ISO 8601 time to epoch seconds."""
    if isinstance(value, str):
        text = value.strip()
        try:
            value = float(text)
        except ValueError:
            try:
                value = datetime.fromisoformat(text).timestamp()
            except (ValueError, OverflowError, OSError):
                return None
    return float(value) if isinstance(value, (int, float)) and is_timestamp(value) else None


def _read_snapshot(path: Path | None) -> _LegacySnapshot:
    items: dict[str, PhotoSnapshotItem] = {}
    without_mod_ts: set[str] = set()
    for uid, row in _iter_rows(path, "--snapshot-jsonl") if path else ():
        with _reading("--snapshot-jsonl"):
            albums, keywords = _names(row, "albums"), _names(row, "keywords")
        mod_ts = _epoch(row.get("mod_ts"))
        if mod_ts is None:
            without_mod_ts.add(uid)
        else:
            without_mod_ts.discard(uid)
        items[uid] = PhotoSnapshotItem(
            uuid=uid,
            original_filename=str(row.get("original_filename") or ""),
            date=str(row.get("date") or ""),
            albums=albums,
            keywords=keywords,
            favorite=row.get("favorite") in (True, 1),
            mod_ts=mod_ts or 0.0,
        )
    return _LegacySnapshot(items, frozenset(without_mod_ts))


def _read_bridge_writes(path: Path | None) -> dict[_WriteKey, _Write]:
    """Replay the legacy log, so that only albums the bridge still owns are left.

    Rows of one operation are merged, because the ledger uses only the last row of each.
    """
    writes: dict[_WriteKey, _Write] = {}
    by_uuid: dict[str, list[_Write]] = {}
    failed = 0
    for uid, row in _iter_rows(path, "--bridge-writes-jsonl") if path else ():
        if str(row.get("status", "")).lower() in _FAILED_STATUSES:
            failed += 1
            continue
        with _reading("--bridge-writes-jsonl"):
            added, removed = _names(row, "albums_added"), _names(row, "albums_removed")
            keywords = _names(row, "keywords_added")
        raw_favorite, raw_ids = row.get("favorite"), row.get("album_ids")
        favorite = raw_favorite if isinstance(raw_favorite, bool) else None
        album_ids = raw_ids if isinstance(raw_ids, dict) else {}
        applied = _epoch(row.get("applied_at"))
        applied = _epoch(row.get("timestamp")) if applied is None else applied
        _remove_albums(by_uuid.get(uid, []), removed, applied or 0.0)
        op_hash = str(row.get("op_hash") or "") or compute_op_hash(
            albums_to_add=added,
            albums_to_remove=removed,
            keywords_to_add=keywords,
            favorite=favorite,
        )
        write = writes.get((uid, op_hash))
        if write is None:
            write = writes[(uid, op_hash)] = _Write()
            by_uuid.setdefault(uid, []).append(write)
        write.albums.update({album: str(album_ids.get(album) or "") for album in added})
        write.keywords.update(dict.fromkeys(keywords))
        write.favorite = write.favorite if favorite is None else favorite
        write.timestamp = max(write.timestamp, applied or 0.0)
    _warn_ignored("--bridge-writes-jsonl", failed, "with the status of a failed write")
    return writes


def _remove_albums(earlier: list[_Write], removed: tuple[str, ...], when: float) -> None:
    gone = {normalize_album_name(album) for album in removed}
    for write in earlier if gone else ():
        write.removed_at = max(write.removed_at, when)
        write.albums = {
            album: album_id
            for album, album_id in write.albums.items()
            if normalize_album_name(album) not in gone
        }


def _read_ledger_state(
    ledger: ProvenanceLedger,
) -> tuple[dict[str, PhotoSnapshotItem], dict[_WriteKey, LedgerEntry]]:
    """Return the confirmed snapshot and the operations that `state_dir` already has."""
    try:
        recorded = {(entry.uuid, entry.op_hash): entry for entry in ledger.read_entries()}
    except (KeyError, TypeError, ValueError) as exc:
        raise CloudAlbumSyncError(
            f"{LEDGER_FILE} in state_dir was not written by cas. Move it out of state_dir, then "
            "pass its new path to --bridge-writes-jsonl."
        ) from exc
    try:
        return ledger.load_confirmed_snapshot(), recorded
    except (AttributeError, TypeError, ValueError) as exc:
        raise CloudAlbumSyncError(
            f"{CONFIRMED_SNAPSHOT_FILE} in state_dir is damaged; nothing was imported."
        ) from exc


# --- export.db -------------------------------------------------------------------------------


def _read_export(config: AppConfig, path: Path | None, state: Path, work: Path) -> _LegacyExport:
    if path is None:
        return _LegacyExport({}, {}, {}, None)
    source_dir, name = _locate(path)
    with _reading("--export-db"):
        source = _stage_db(source_dir, name, work / "source")
        with contextlib.closing(sqlite3.connect(sqlite_ro_uri(source), uri=True)) as conn:
            columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(export_data)")}
            if "dest_size" in columns:
                raw_rows = list(conn.execute("SELECT uuid, filepath, dest_size FROM export_data"))
            else:
                raw_rows = [
                    (raw_uuid, raw_path, None)
                    for raw_uuid, raw_path in conn.execute("SELECT uuid, filepath FROM export_data")
                ]
            rows = {(raw_uuid, raw_path) for raw_uuid, raw_path, _raw_size in raw_rows}
            relpaths, sizes = _group_relpaths(raw_rows, config.spool.dir)
            photoinfo = _read_photoinfo(conn, relpaths)
    in_place = (source_dir, name) == (config.state_dir.resolve(), EXPORT_DB_FILE)
    canonical = _canonical_rows(rows, config.spool.dir)
    if in_place:
        # The staged copy has the same rows; reinstall it only to store canonical paths.
        install = canonical != rows
    else:
        install = _needs_install(canonical, state, work / "current", config.spool.dir)
    if install:
        with _reading("--export-db"):
            _normalize_staged_paths(source, raw_rows, config.spool.dir)
    return _LegacyExport(relpaths, sizes, photoinfo, source if install else None)


def _normalize_staged_paths(
    source: Path, raw_rows: Sequence[tuple[Any, Any, Any]], spool_dir: Path
) -> None:
    """Store the spool-relative path in the staged copy, as transfer and the bridge match it."""
    changes = {}
    for _uid, raw_path, _size in raw_rows:
        relpath = _spool_relpath(str(raw_path or ""), spool_dir)
        if relpath is not None and relpath != raw_path:
            changes[raw_path] = relpath
    if not changes:
        return
    with contextlib.closing(sqlite3.connect(source)) as conn:
        conn.executemany(
            "UPDATE export_data SET filepath = ? WHERE filepath = ?",
            [(new, old) for old, new in changes.items()],
        )
        conn.commit()


def _group_relpaths(
    raw_rows: Sequence[tuple[Any, Any, Any]], spool_dir: Path
) -> tuple[dict[str, set[str]], dict[str, int | None]]:
    grouped: dict[str, set[str]] = {}
    sizes: dict[str, int | None] = {}
    ignored = 0
    for raw_uuid, raw_path, raw_size in raw_rows:
        uid = str(raw_uuid).strip().upper()
        relpath = _spool_relpath(str(raw_path or ""), spool_dir)
        if relpath is None or not is_valid_uuid(uid):
            ignored += 1
            continue
        grouped.setdefault(uid, set()).add(relpath)
        valid_size = (
            raw_size
            if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0
            else None
        )
        if relpath not in sizes:
            sizes[relpath] = valid_size
        elif sizes[relpath] != valid_size:
            sizes[relpath] = None
    _warn_ignored("--export-db", ignored, "without a valid UUID or with a path outside spool.dir")
    return grouped, sizes


def _spool_relpath(raw: str, spool_dir: Path) -> str | None:
    path = posixpath.normpath(raw)
    if path.startswith("/"):
        try:
            path = Path(path).resolve().relative_to(spool_dir.resolve()).as_posix()
        except ValueError:
            return None
    return None if path in (".", "..") or path.startswith("../") else path


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    query = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
    return conn.execute(query, (name,)).fetchone() is not None


def _read_photoinfo(conn: sqlite3.Connection, wanted: dict[str, set[str]]) -> dict[str, _Signature]:
    """Read the signature at export time of each photo whose details are usable."""
    found: dict[str, _Signature] = {}
    if not _has_table(conn, "photoinfo"):
        return found
    for raw_uuid, raw_info in conn.execute("SELECT uuid, photoinfo FROM photoinfo"):
        uid = str(raw_uuid).strip().upper()
        if uid not in wanted:
            continue
        try:
            info = json.loads(raw_info)
        except (TypeError, ValueError):
            continue
        if isinstance(info, dict) and info.get("original_filename"):
            found[uid] = (
                _epoch(info.get("date_modified")) or 0.0,
                asset_signature(str(info["original_filename"]), str(info.get("date") or "")),
            )
    return found


def _canonical_rows(rows: set[tuple[Any, Any]], spool_dir: Path) -> set[tuple[Any, Any]]:
    """Write each path as the spool-relative path that the installed database stores."""
    canonical: set[tuple[Any, Any]] = set()
    for raw_uuid, raw_path in rows:
        relpath = _spool_relpath(str(raw_path or ""), spool_dir)
        canonical.add((raw_uuid, raw_path if relpath is None else relpath))
    return canonical


def _needs_install(rows: set[tuple[Any, Any]], state: Path, work: Path, spool_dir: Path) -> bool:
    """Whether the legacy database replaces the one in `state`; never drops a recorded file."""
    try:
        staged = _stage_db(state, EXPORT_DB_FILE, work)
        with contextlib.closing(sqlite3.connect(sqlite_ro_uri(staged), uri=True)) as conn:
            current: set[tuple[Any, Any]] = set()
            if _has_table(conn, "export_data"):
                current.update(conn.execute("SELECT uuid, filepath FROM export_data"))
    except FileNotFoundError:
        return True
    except (OSError, sqlite3.Error) as exc:
        raise CloudAlbumSyncError(
            f"The {EXPORT_DB_FILE} in state_dir cannot be read; nothing was imported."
        ) from exc
    if not current:
        return True
    current = _canonical_rows(current, spool_dir)
    if rows <= current:
        return False
    if current <= rows:
        return True
    raise ConfigError(
        f"state_dir already has an {EXPORT_DB_FILE} with files that --export-db does not list. "
        "Move it out of state_dir first if you want to replace it; nothing was imported."
    )


def _install_export_db(source: Path, state: Path) -> None:
    fd = os.open(source, os.O_RDWR)
    try:
        _flush_and_sync_fd(fd)
    finally:
        os.close(fd)
    with PinnedDir(source.parent) as staged, PinnedDir(state) as pinned:
        for backup_path in state.glob(f".{EXPORT_DB_FILE}*.bak"):
            original_name = backup_path.name[1:-4].rsplit(".", 1)[0]
            with contextlib.suppress(OSError):
                if pinned.lstat(original_name) is None:
                    os.replace(
                        backup_path.name,
                        original_name,
                        src_dir_fd=pinned.fd,
                        dst_dir_fd=pinned.fd,
                    )
        if pinned.lstat(EXPORT_DB_FILE) is not None:
            # Fold committed WAL rows into the main file first, so that an interruption after
            # the side files move away still leaves a complete old database.
            try:
                with contextlib.closing(sqlite3.connect(state / EXPORT_DB_FILE)) as conn:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error as exc:
                raise CloudAlbumSyncError(
                    f"The {EXPORT_DB_FILE} in state_dir cannot be read; nothing was imported."
                ) from exc
        # Move side files aside before replacing so a failed replace can restore them,
        # while a succeeded replace never lets SQLite replay the old WAL onto the new DB.
        backed_up: list[tuple[str, str]] = []
        try:
            for suffix in (*_SQLITE_SIDE_FILES, "-shm"):
                name = EXPORT_DB_FILE + suffix
                if pinned.lstat(name) is not None:
                    backup = f".{name}.{os.getpid()}.bak"
                    os.replace(name, backup, src_dir_fd=pinned.fd, dst_dir_fd=pinned.fd)
                    backed_up.append((name, backup))
            os.replace(source.name, EXPORT_DB_FILE, src_dir_fd=staged.fd, dst_dir_fd=pinned.fd)
        except OSError:
            for name, backup in backed_up:
                with contextlib.suppress(OSError):
                    os.replace(backup, name, src_dir_fd=pinned.fd, dst_dir_fd=pinned.fd)
            raise
        for _name, backup in backed_up:
            pinned.unlink(backup)


# --- Private copies --------------------------------------------------------------------------


def _stamps(pinned: PinnedDir, names: Sequence[str]) -> object:
    stats = [pinned.lstat(name) for name in names]
    return [st and (st.st_ino, st.st_size, st.st_mtime_ns) for st in stats]


def _copy_files(source_dir: Path, names: Sequence[str], target_dir: Path) -> None:
    """Copy the files that exist, as one consistent set and without following symlinks."""

    def private(path: str, flags: int) -> int:
        return os.open(path, flags, 0o600)

    with PinnedDir(source_dir) as pinned:
        for _ in range(_COPY_ATTEMPTS):
            before = _stamps(pinned, names)
            for name in names:
                target = target_dir / name
                target.unlink(missing_ok=True)
                with (
                    contextlib.suppress(FileNotFoundError),
                    pinned.open_bytes(name) as reader,
                    open(target, "wb", opener=private) as writer,
                ):
                    shutil.copyfileobj(reader, writer)
            if _stamps(pinned, names) == before:
                return
    raise CloudAlbumSyncError("A file changed while it was read; try again when no run is active.")


def _stage_db(source_dir: Path, name: str, work: Path) -> Path:
    """Copy a database into `work` as one file, because SQLite writes next to one it opens."""
    work.mkdir(mode=0o700)
    _copy_files(source_dir, [name, *(name + suffix for suffix in _SQLITE_SIDE_FILES)], work)
    staged = work / name
    if not staged.exists():
        raise FileNotFoundError(2, os.strerror(2))
    with contextlib.closing(sqlite3.connect(staged)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    return staged


def _copy_state(state_dir: Path, target: Path, *, with_export_db: bool) -> None:
    databases = [SYNC_STATE_DB_NAME, *([EXPORT_DB_FILE] if with_export_db else [])]
    names = [db + suffix for db in databases for suffix in ("", *_SQLITE_SIDE_FILES)]
    names += [SNAPSHOT_FILE, CONFIRMED_SNAPSHOT_FILE, LEDGER_FILE, EXPORT_SIGNATURES_FILE]
    try:
        _copy_files(state_dir, names, target)
    except FileNotFoundError:
        return  # no state_dir yet
    except OSError as exc:
        raise CloudAlbumSyncError(f"Cannot read state_dir: {exc.strerror}") from exc


# --- Writing state ---------------------------------------------------------------------------


def _with_mod_ts(
    snapshot: _LegacySnapshot, photoinfo: dict[str, _Signature], saved: dict[str, _Signature]
) -> dict[str, PhotoSnapshotItem]:
    """Fill in the modification times that the legacy snapshot does not have."""
    items = dict(snapshot.items)
    for uid in snapshot.without_mod_ts:
        known = saved.get(uid) or photoinfo.get(uid)
        if known is not None:
            items[uid] = replace(items[uid], mod_ts=known[0])
    return items


def _save_first_photos_snapshot(state: Path, items: dict[str, PhotoSnapshotItem]) -> None:
    """Save `photos_snapshot.json` unless there is one, which comes from Photos itself."""
    text = json.dumps({uid: item.to_dict() for uid, item in items.items()}, sort_keys=True)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    with PinnedDir(state) as pinned:
        if pinned.lstat(SNAPSHOT_FILE) is None:
            pinned.write_atomic(SNAPSHOT_FILE, text, mode=0o600)
            pinned.write_atomic(SNAPSHOT_SHA_FILE, digest + "\n", mode=0o600)


def _is_staged_export_complete(
    relpaths: set[str],
    manifest: dict[str, FileStatStamp],
    sizes: dict[str, int | None],
    *,
    sidecar_xmp: bool,
) -> bool:
    """True when nothing for this asset is staged, or every staged file matches `export.db`."""
    if not (relpaths & manifest.keys()):
        return True
    if not relpaths <= manifest.keys():
        return False
    for relpath in relpaths:
        expected = sizes.get(relpath)
        if expected is None or manifest[relpath].st_size != expected:
            return False
    return not sidecar_xmp or any(relpath.lower().endswith(".xmp") for relpath in relpaths)


def _save_synced(
    store: SyncStateStore,
    export: _LegacyExport,
    items: dict[str, PhotoSnapshotItem],
    saved_signatures: dict[str, _Signature],
    *,
    spool_manifest: dict[str, FileStatStamp],
    sidecar_xmp: bool,
) -> list[SyncedAssetRecord]:
    """Record the exported photos, except those that already have a usable record.

    Their record belongs to the version `cas` sent last. A signature from a newer snapshot would
    mark a later edit as sent, and it would never be exported. Incomplete staged exports are also
    skipped so the next sync re-exports and repairs them.
    """
    signatures = {**export.photoinfo, **saved_signatures}
    newer_than_export = 0
    for uid, item in items.items():
        if item.original_filename and item.date:
            export_sig = export.photoinfo.get(uid)
            if export_sig and item.mod_ts > export_sig[0]:
                newer_than_export += 1
            signatures[uid] = (
                item.mod_ts,
                asset_signature(item.original_filename, item.date),
            )
    _warn_ignored(
        "--snapshot-jsonl", newer_than_export, "with a modification time newer than the export"
    )
    usable = {
        uid
        for uid, record in store.list_synced().items()
        if record.metadata_sig and record.apple_mod_ts >= 0.0
    }
    now = time.time()
    records = []
    for uid in sorted(export.relpaths.keys() - usable):
        if not _is_staged_export_complete(
            export.relpaths[uid],
            spool_manifest,
            export.sizes,
            sidecar_xmp=sidecar_xmp,
        ):
            continue
        mod_ts, signature = signatures.get(uid, (0.0, ""))
        relpaths = tuple(sorted(export.relpaths[uid]))
        records.append(SyncedAssetRecord(uid, mod_ts, signature, relpaths, now))
    store.upsert_synced_assets(records)
    return records


def _bindable_records(
    store: SyncStateStore,
    export: _LegacyExport,
    manifest: dict[str, FileStatStamp],
    *,
    sidecar_xmp: bool,
) -> list[SyncedAssetRecord]:
    """Usable records that match the legacy export, so a retry repairs bindings it missed.

    A record of another version, such as a newer one `cas` sent, never labels the legacy files.
    """
    return [
        record
        for uid, record in store.list_synced().items()
        if uid in export.relpaths
        and record.metadata_sig
        and record.apple_mod_ts >= 0.0
        and export.photoinfo.get(uid) == (record.apple_mod_ts, record.metadata_sig)
        and _is_staged_export_complete(
            set(record.exported_relpaths), manifest, export.sizes, sidecar_xmp=sidecar_xmp
        )
    ]


def _seed_export_signatures(
    state: Path,
    manifest: dict[str, FileStatStamp],
    records: Sequence[SyncedAssetRecord],
) -> None:
    """Bind already-staged spool files to newly imported records so transfer preserves them."""
    if not records or not manifest:
        return
    existing = load_export_signatures(state)
    updated = dict(existing)
    changed = False
    for record in records:
        if not record.metadata_sig or record.apple_mod_ts < 0.0:
            continue
        for relpath in record.exported_relpaths:
            if relpath in updated:
                continue
            stamp = manifest.get(relpath)
            if stamp is None:
                continue
            updated[relpath] = {
                "uuid": record.uuid,
                "apple_mod_ts": record.apple_mod_ts,
                "metadata_sig": record.metadata_sig,
                "st_ino": stamp.st_ino,
                "st_size": stamp.st_size,
                "st_mtime_ns": stamp.st_mtime_ns,
            }
            changed = True
    if changed:
        save_export_signatures(state, updated)


def _revoked_entries(
    writes: dict[_WriteKey, _Write], recorded: dict[_WriteKey, LedgerEntry]
) -> list[LedgerEntry]:
    """Corrections for imported operations whose albums a later legacy row removed or re-added."""
    corrections = []
    for key, write in writes.items():
        entry = recorded.get(key)
        # A newer entry was written by `cas` itself, and it wins over the legacy log.
        latest = max(write.timestamp, write.removed_at)
        if entry is None or entry.status != "confirmed_in_sqlite" or entry.timestamp > latest:
            continue
        owned = {normalize_album_name(album) for album in write.albums}
        kept = [a for a in entry.albums_added if normalize_album_name(a) in owned]
        have = {normalize_album_name(a) for a in kept}
        # Only an album that the log removed and added again is restored; an entry that `cas`
        # recorded without it keeps its own albums.
        restored = (
            [a for a in write.albums if normalize_album_name(a) not in have]
            if write.removed_at
            else []
        )
        albums = (*kept, *restored)
        if albums != entry.albums_added:
            ids = {
                album: album_id
                for album, album_id in {**entry.album_ids, **write.albums}.items()
                if album in albums and album_id
            }
            corrections.append(replace(entry, albums_added=albums, album_ids=ids))
    return corrections


def _new_ledger_entries(
    writes: dict[_WriteKey, _Write], recorded: dict[_WriteKey, LedgerEntry]
) -> list[LedgerEntry]:
    return [
        LedgerEntry(
            uuid=uid,
            op_hash=op_hash,
            status="confirmed_in_sqlite",
            timestamp=write.timestamp,
            albums_added=tuple(write.albums),
            album_ids={album: album_id for album, album_id in write.albums.items() if album_id},
            keywords_added=tuple(write.keywords),
            favorite=write.favorite,
        )
        for (uid, op_hash), write in writes.items()
        if (uid, op_hash) not in recorded
        and (write.albums or write.keywords or write.favorite is not None)
    ]
